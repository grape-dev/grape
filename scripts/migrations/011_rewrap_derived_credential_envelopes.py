"""迁移 011：把「JWT_SECRET 派生密钥」封的凭据信封重封到独立 credential_keys（2026-12-19）。

背景
----
旧实现把 ``sha256(JWT_SECRET)`` 直接当 AES-256-GCM 密钥，于是
  ① 密钥未分离：JWT_SECRET 既签 token 又开全部凭据（泄露一次 = bot token / PAT 全解）；
  ② KDF 过弱：单轮 sha256、无盐、无域分隔。
代码侧已改为「生产禁止派生 + HKDF-SHA256 + 独立 credential_keys」，本脚本修存量：
把仍然挂在派生密钥上的信封解开，用**当前签发 kid**（必须是 security.json 里显式
配置、与 JWT_SECRET 无关的独立密钥）重封。

处理范围（kid 白名单，其它 kid 一律不动）
----------------------------------------
* ``derived``            —— 最早的无版本派生 kid（sha256(JWT_SECRET)）
* ``derived-<8hex>``     —— 版本化后的 sha256 派生 kid
* ``hkdf2-<8hex>``       —— 新 HKDF 派生 kid（同样与 JWT_SECRET 同源，需迁走）
* ``dev``                —— 内置公开常量（等价明文存凭据）

支持两种容器格式 + 一种内嵌形态：
* 裸信封 ``<kid>:<nonce_b64>:<ct_b64>``（大多数列）；
* 任务信封 ``enc:v1:<kid>:<nonce_b64>:<ct_b64>``（``agent_tasks.env_extra``）；
* JSON 内嵌：``oauth_states.data_json`` 里 ``{"oauth_access_token_enc": "<信封>"}``——
  整列不是信封，按 JSON 解析后逐字符串叶子重封（见 ``JSON_MANIFEST``）。

计数口径：dry-run 的「命中/可重封/解不开」单位是**信封**；JSON 一行可能含多个。
``oauth_states`` 行有 10 分钟 TTL + 懒删除，残留会自然消退，但 dry-run 仍会把它列出来，
不能据此认为「迁移后与 JWT_SECRET 无推导关系」——JSON 列也要跑到 0。

口径
----
* 默认 dry-run，只统计不改数据；``--apply`` 才写库；
* 写前备份到 ``grape_t_rewrap_011_bak_<UTC>_<pid>``（表名/列名/主键值/旧值/新值/时间）；
  ``--apply`` 按 (表,列) 流式扫描，默认 ``--batch-size 500`` 分批备份+更新+提交
  （降低长事务/峰值内存；dry-run 不持有 ready 值列表）。apply 对单列主键表按主键
  ``WHERE pk=? AND 列=旧值`` 定位更新（走主键索引），不再在大表上逐条全表扫描；无单列
  主键时保留按旧值匹配的兼容回退。备份表记录 ``row_pk``，回滚同样可按主键定位；
* 幂等：跑完再 dry-run 应为 0 行可迁；
* 当前签发 kid 若本身还是派生/dev → 拒绝执行（先配独立 credential_keys，
  否则只是把密文从一枚弱密钥搬到另一枚弱密钥）；
* 解不开的行（换过 JWT_SECRET 且无旧密钥副本）保持原样并计入 undecodable，
  处置是让账号重配凭据，而不是伪造成功；
* 退出码：0=成功（含显式 ``--accept-undecodable`` 接受残留不可解）；
  1=仍有可迁移残留；2=参数/依赖/签发密钥/重封失败/MySQL 拓扑不匹配（schema 模式或连错库）
  /未登记表列命中且未 ``--accept-unlisted``/未登记扫描失败；
  3=仍有不可解残留（默认，需先重配凭据或显式接受）。

未登记表列扫描（覆盖自证）
----------------------------
``MANIFEST`` / ``JSON_MANIFEST`` 是手工维护的覆盖清单：凭据实现新增表/列时必须同步登记，
否则该列会被当成普通文本静默跳过，dry-run 的「0 命中」也就不再能证明「迁移后与
JWT_SECRET 无推导关系」。为把遗漏变成显式失败，脚本默认在 dry-run/apply 之前扫描当前库
所有基表的文本型/JSON 列，包括清单表中未列出的列：先用 LIKE 粗筛 ``derived:`` /
``derived-`` / ``hkdf2-`` / ``dev:`` 形态（``enc:v1:`` 包装与 JSON 字符串叶子同样命中），
再由 Python 按信封形态精判（命中数按信封计，与 MANIFEST 扫描同口径）。逐列只输出
``table.column=count``，不打印值；备份表 ``grape_t_rewrap_011_bak_*``（以及历史遗留前缀
``grape_rewrap_011_bak_*``）与内部表（SQLite
``sqlite_*``、迁移台账 ``grape_t_schema_migrations``）不参与扫描。命中且未显式接受时报告并返回 2；
``--accept-unlisted`` 表示知悉未登记命中仍继续；``--no-scan-unlisted`` 跳过扫描，
此时 dry-run 不再证明覆盖完整。

扫描只认形态、不解密，边界是：不扫视图与非文本/JSON 列；JSON 只认字符串叶子；
单元格只认整值为裸信封或 ``enc:v1:`` 信封、或 JSON 字符串叶子为信封；kid 只认
``_is_legacy_kid`` 覆盖的家族。新增 kid、容器格式或承载方式时，必须同时更新迁移清单与
这里的扫描模式，否则扫描也会漏。

扫描成本与维护窗口
------------------
扫描会遍历当前库所有基表的文本/JSON 列并逐列 LIKE 粗筛，成本随未登记文本列数量与表数据量
增长，不只是清单里的那几列；大库请在维护窗口执行，并尽量把已知凭据列登记进清单（登记列
不再进入未登记扫描）。apply 按旧值匹配更新：计划之后并发写入的新信封、或计划与 UPDATE 之间被
改写的旧值都会漏改；apply 后的复核只覆盖清单内列，发现残留时以 exit 1 提示，需重跑直至
复核与 dry-run 都干净。未登记列在扫描之后新增的写入不会被本次 apply 覆盖。因此 apply
期间应停止写入（至少停掉会落凭据信封的进程）；无法停写时按「apply → 复核 → 再 dry-run」
多轮收敛，不能以单次 dry-run 0 命中作为与 JWT_SECRET 脱钩的证明。

为什么优先按主键、无主键才按值匹配
--------------------------------
信封里带随机 nonce，同一明文每行密文不同；但大表上 ``WHERE BINARY col=<旧密文>``
没有索引会退化成每条 UPDATE 全表扫描（40k 行/3000 条实测约 10 分钟）。apply 在扫描时
同时取单列主键值，按 ``WHERE pk=<row_pk> AND BINARY col=<旧密文>`` 更新，既走主键索引
又保留并发写保护（旧值已被改则本条不命中）。没有单列主键（或复合主键）的表回退旧的
按值匹配逻辑，仍保持幂等（重跑匹配不到即 0 行）；备份表 ``row_pk`` 记录主键便于回滚。

用法（三库拓扑：一个域一个库，按域的 DEVOPS_DB_* 连）
----------------------------------------------------
    set -a && . /etc/grape/grape.env && . /etc/grape/domain-db.env && set +a
    export DEVOPS_DB_BACKEND=mysql DEVOPS_DB_HOST=... DEVOPS_DB_NAME=... \
           DEVOPS_DB_USER=... DEVOPS_DB_PASSWORD=...
    .venv/bin/python3 scripts/migrations/011_rewrap_derived_credential_envelopes.py           # dry-run
    .venv/bin/python3 scripts/migrations/011_rewrap_derived_credential_envelopes.py --apply

MySQL 下脚本按当前 ``DATABASE()`` 自动识别拓扑：库里已有清单裸表（按域单库，生产三库）时，
进程内固定 ``GRAPE_SCHEMA_MODE=0``（无需运维手工设置），SQL 里的表名保持裸名；清单表只落在
``grape_mgmt``/``grape_runtime``/``grape_insight`` schema 时拒绝执行并返回 2（改连各域库，或改用
对应 schema 迁移方案）；当前库与这些 schema 都没有清单表时同样报错返回 2，避免连错库误报
「无需变更」。

生产执行前必须先做的两件事（P0，顺序不能反）
--------------------------------------------
1. 在 ``configs/security.json`` 写独立密钥（与 JWT_SECRET 无任何关系，随机 32 字节）：
       credential_keys = "<kid>:<base64-32B>"      # 例：ck1:$(openssl rand -base64 32)
   并让**四进程（mgmt/runtime/insight/worker）+ 每台 worker 机型**读到同一份
   （含没有 security.json 的机型——缺这份的进程会在写/解任务信封时报错）；旧 kid 保留在环里用于回滚。
2. 代码升级（security_config 的 HKDF + 生产禁止派生），再跑本脚本 dry-run 对账。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import uuid

_MIGRATION_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MIGRATION_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

#: 任务信封前缀（agent_tasks.env_extra）
TASK_ENVELOPE_PREFIX = "enc:v1:"

#: 需要迁走的 kid 家族（前缀匹配用 startswith，精确匹配用 ==）
LEGACY_KIDS = ("derived", "dev", "hkdf2-")

#: 内置 dev 常量密钥（公开常量，只用于解密存量）
DEV_KEY = b"0" * 32

#: 承载凭据信封的 (表, [列]) 清单。表/列不存在时自动跳过，三库拓扑可共用一份清单。
#: 只列「这些列的值确实由 credential_crypto 落库」的字段，避免误伤普通文本。
MANIFEST = [
    ("user_credentials", ["config_json"]),
    ("external_identities", ["access_token", "refresh_token"]),
    ("grape_t_repo_platforms", ["bot_token_enc"]),
    ("grape_t_bot_accounts", ["token_enc"]),
    ("grape_t_oauth_channels", ["client_id_enc", "client_secret_enc"]),
    ("grape_t_plugin_credential_vault", ["secret"]),
    ("grape_t_user_llm_credentials", ["api_key_enc"]),
    ("grape_t_repo_llm_credentials", ["api_key_enc"]),
    ("grape_t_sandbox_provider_config", ["api_key_enc"]),
    ("grape_t_install_records", ["token_cipher"]),
    ("grape_t_repo_credentials", ["value"]),
    ("grape_t_system_credentials", ["value"]),
    ("agent_tasks", ["env_extra"]),
    ("user_accounts", ["gitcode_api_token", "github_api_token", "feishu_app_secret",
                       "huawei_cloud_ak", "huawei_cloud_sk", "hw_iam_password"]),
    ("managed_repos", ["bot_gitee_token", "bot_gitlab_token", "bot_github_token",
                       "bot_gitcode_token", "webhook_secret", "gitee_webhook_token",
                       "gitlab_webhook_token", "github_webhook_token",
                       "gitcode_webhook_token"]),
    ("devops_agent_session", ["im_app_secret", "repo_gitcode_token", "repo_github_token"]),
    ("chat_agent_session", ["im_app_secret"]),
]

#: 列值是 JSON、信封嵌在字符串叶子上的字段（整列本身不是信封）。
#: 只列「实现里确实把信封塞进 JSON 值」的字段：当前是 oauth_states.data_json，
#: 形如 ``{"oauth_access_token_enc": "derived-xxxx:<nonce>:<ct>", "provider": ...}``。
#: 这些行同样计入「命中/可重封/解不开」，避免 dry-run 漏报造成「迁移后与 JWT_SECRET
#: 无推导关系」的过度承诺。
JSON_MANIFEST = [
    ("oauth_states", ["data_json"]),
]

#: 未登记表列粗筛模式：SQL 先按这些子串取候选值，再由 Python 按信封形态精判。
#: 覆盖四个历史 kid 家族；``enc:v1:`` 包装与 JSON 字符串叶子同样包含这些子串。
_UNLISTED_LIKE_PATTERNS = ("%derived:%", "%derived-%", "%hkdf2-%", "%dev:%")

#: 扫描 keyed 行时每批 fetchmany 行数：限制 Python 侧候选/主键聚合的内存峰值，
#: 1000 行为本地内存与查询往返的经验折中；生产等规模内存/耗时按 B-01 实测回填
#: （见 docs/security/key-rotation.md §9.1）。
# <undecided: 需大表扫描内存占用与 fetch 往返实测后校准>
# INSUFFICIENT DATA TO VERIFY（B-01/待决策清单，见 docs/security/key-rotation.md §9）
_SCAN_FETCH_BATCH_SIZE = 1000

#: 本迁移写出的备份表前缀；其内容就是待迁/已迁信封，不算未登记业务列。
_BACKUP_TABLE_PREFIX = "grape_t_rewrap_011_bak_"
#: 旧版本/演练留下的备份表前缀：同样不是业务表，避免测试/旧快照库 dry-run 被误判挡下。
#: 新脚本只创建新前缀；旧前缀仅供未登记扫描排除，不承诺 --rollback 兼容。
_LEGACY_BACKUP_TABLE_PREFIXES = ("grape_rewrap_011_bak_",)
# <undecided: 生产/等规模下每批备份+UPDATE+提交的锁等待与主从延迟需要实测>
# INSUFFICIENT DATA TO VERIFY（B-01/待决策清单，见 docs/security/key-rotation.md §9）
_DEFAULT_BATCH_SIZE = 500

#: 不承载业务凭据的内部表；SQLite 引擎表另按 ``sqlite_`` 前缀排除。
_INTERNAL_TABLES = frozenset({"grape_t_schema_migrations"})


def _split_envelope(raw: str) -> tuple[str, str] | None:
    """拆出 (容器前缀, 信封)。非信封形态返回 None。

    只接受两种容器：裸 ``<kid>:<nonce>:<ct>`` 与 ``enc:v1:<kid>:<nonce>:<ct>``。
    """
    if not raw:
        return None
    prefix = ""
    body = raw
    if raw.startswith(TASK_ENVELOPE_PREFIX):
        prefix = TASK_ENVELOPE_PREFIX
        body = raw[len(TASK_ENVELOPE_PREFIX):]
    parts = body.split(":", 2)
    if len(parts) != 3 or not parts[0]:
        return None
    return prefix, body


def _is_legacy_kid(kid: str) -> bool:
    return kid in ("derived", "dev") or kid.startswith("derived-") or kid.startswith("hkdf2-")


def _is_legacy_scalar_envelope(raw: str) -> bool:
    """标量列候选值快速判定：必须是合法信封且 kid 为历史派生/dev 家族。"""
    got = _split_envelope(raw)
    return bool(got and _is_legacy_kid(got[1].split(":", 1)[0]))


def _json_has_legacy_envelope(raw: str) -> bool:
    """JSON 列轻量筛选：存在历史家族信封字符串叶子才保留（不解析/不解密）。"""
    import json as _json

    try:
        obj = _json.loads(raw)
    except (TypeError, ValueError):
        return False

    def walk(node) -> bool:
        if isinstance(node, str):
            return _is_legacy_scalar_envelope(node)
        if isinstance(node, dict):
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False

    return walk(obj)


class _RingAccessError(RuntimeError):
    """密钥环访问/加载异常：不能降级成「派生可解/不可解」结论，main 按 exit 2 失败。"""


def _legacy_key_for_kid(kid: str) -> bytes | None:
    """按 kid 取「能解开这条存量密文」的密钥（解密用，绝不签发）。

    兼容两种部署口径：旧信封 kid 在密钥环内（文档 §3.3 建议把 derived-<hash8> 加进环）
    或只在 JWT_SECRET 环境变量里可派生。先查环，再回落派生。
    """
    if kid == "dev":
        return DEV_KEY
    try:
        from src.domains.mgmt.auth import credential_crypto as _cc
        _ring_key = _cc._get_key_by_id(kid)
    except (ImportError, ModuleNotFoundError):
        raise
    except Exception as e:  # noqa: BLE001 - 环访问异常必须显式失败，不静默回落
        raise _RingAccessError(
            f"密钥环访问失败（kid={kid}）：{type(e).__name__}: {e}") from e
    if _ring_key:
        return _ring_key
    from src.kernel.security_config import derived_credential_key_for_kid
    return derived_credential_key_for_kid(kid)


def _decrypt_envelope(body: str) -> str:
    """解开裸信封 → 明文（AES-256-GCM）。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    kid, nonce_b64, ct_b64 = body.split(":", 2)
    key = _legacy_key_for_kid(kid)
    if key is None:
        raise KeyError(f"no key for kid={kid}")
    plain = AESGCM(key).decrypt(base64.b64decode(nonce_b64), base64.b64decode(ct_b64), None)
    return plain.decode()


def _ph(conn) -> str:
    """参数占位符：MySQL ``%s`` / SQLite ``?``。

    方言优先按 DEVOPS_DB_BACKEND 判定（与 mysql_compat.get_db_backend 同口径）；
    未配置时才执行一次 ``SELECT %s`` 探测并异常回退 ``?``（本地/SQLite 兼容路径）。
    注意：该探测无法区分「SQLite 方言」与「MySQL 连接/权限异常」，生产部署
    必须显式设置 DEVOPS_DB_BACKEND=mysql，不能用缺省探测判定方言。
    """
    backend = os.environ.get("DEVOPS_DB_BACKEND", "").strip().lower()
    if backend in ("mysql", "rds", "1", "true"):
        return "%s"
    if backend in ("sqlite", "0", "false"):
        return "?"
    cur = conn.cursor()
    try:
        cur.execute("SELECT %s", (1,))
        cur.fetchall()
        return "%s"
    except Exception:
        return "?"


def _mysql_current_database(cur) -> str:
    """MySQL 当前默认库名；空串表示连接没选库，information_schema 将查不到任何表。"""
    cur.execute("SELECT DATABASE()")
    row = cur.fetchone()
    return str(row[0] or "").strip() if row else ""


class _TopologyError(RuntimeError):
    """MySQL 当前库拓扑与脚本支持的按域单库裸表模式不匹配（由 main 转为 exit 2）。"""


def _probe_mysql_topology(conn) -> str | None:
    """探测 MySQL 当前库拓扑，需要时把进程固定到裸表模式。

    返回 ``"bare"`` 表示当前库（``DATABASE()``）含清单裸表，已置 ``GRAPE_SCHEMA_MODE=0``
    让 ``qualify_sql`` 直通（MySQL 未显式设置时默认开启 schema 改写，会把反引号内的裸表名
    改成 ``grape_mgmt.xxx`` 这样的字面表名，按域单库里必然 1146）；返回 ``None`` 表示非
    MySQL，SQLite 路径不探测、不改开关。

    当前库无清单裸表时抛 ``_TopologyError``：清单表只落在 ``grape_*`` schema，或当前库与
    这些 schema 都没有。继续扫描前者会撞 1146/只命中部分表，后者会以 0 命中假成功，都必须
    让 main 失败。
    """
    if _ph(conn) != "%s":
        return None
    cur = conn.cursor()
    db = _mysql_current_database(cur)
    if not db:
        raise _TopologyError(
            "MySQL 当前连接没有默认库（SELECT DATABASE() 为空），无法探测表拓扑；"
            "请用 DEVOPS_DB_NAME 或 DEVOPS_DB_URL 指定目标库后重跑")

    from src.kernel.db import SCHEMAS
    tables = [t for t, _ in MANIFEST] + [t for t, _ in JSON_MANIFEST]
    table_marks = ",".join(["%s"] * len(tables))
    cur.execute(
        "SELECT table_schema, table_name FROM information_schema.tables "
        f"WHERE table_schema=DATABASE() AND table_name IN ({table_marks})",
        tuple(tables))
    if cur.fetchall():
        os.environ["GRAPE_SCHEMA_MODE"] = "0"
        return "bare"

    schema_marks = ",".join(["%s"] * len(SCHEMAS))
    cur.execute(
        "SELECT table_schema, table_name FROM information_schema.tables "
        f"WHERE table_schema IN ({schema_marks}) AND table_name IN ({table_marks})",
        tuple(SCHEMAS) + tuple(tables))
    found_schemas = sorted({str(row[0]) for row in (cur.fetchall() or [])})
    if found_schemas:
        raise _TopologyError(
            f"检测到 schema 模式（清单表位于 grape_* schema：{'/'.join(found_schemas)}，"
            f"当前库 {db} 内没有清单裸表）：本脚本仅支持按域单库裸表模式"
            "（生产三库：一个域一个库、库内裸表）；请把 DEVOPS_DB_* 改为按域连接各域库"
            "（mgmt/runtime/insight 各自库名）后重跑，或改用对应的 schema 迁移方案")
    raise _TopologyError(
        f"当前库 {db} 内既没有清单中的裸表，也没有在 {'/'.join(SCHEMAS)} schema 中"
        "找到清单表：请确认 DEVOPS_DB_NAME/DEVOPS_DB_URL 指向的是 mgmt/runtime/insight 的"
        "域库（三库按域执行）；连错库时不会按「无需变更」放行")


def _existing(conn, table: str, columns: list[str]) -> list[str]:
    """过滤出该库实际存在的表/列（三库拓扑共用清单）。

    MySQL 元数据查询异常必须上抛：把「查不了」当成「表不存在」会让所有表被静默跳过，
    脚本随后以 0 变更成功退出，而按文档下一步轮换 JWT_SECRET 会让残留信封永久不可解。
    SQLite 的 PRAGMA table_info 对不存在的表返回空集，空集就是「不存在」的答案。
    """
    cur = conn.cursor()
    if _ph(conn) == "%s":
        if not _mysql_current_database(cur):
            raise RuntimeError(
                "MySQL 当前连接没有默认库（SELECT DATABASE() 为空），无法确认表是否存在；"
                "请用 DEVOPS_DB_NAME 或 DEVOPS_DB_URL 指定目标库后重跑")
        cur.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=DATABASE() AND table_name=%s", (table,))
        have = {row[0] for row in (cur.fetchall() or [])}
    else:
        cur.execute(f"PRAGMA table_info(`{table}`)")
        have = {row[1] for row in (cur.fetchall() or [])}
    return [c for c in columns if c in have]


def _scan(conn, table: str, column: str, ph: str) -> list[str]:
    """取该列中形如信封的值（SQL 粗筛，Python 精判）。"""
    cur = conn.cursor()
    if ph == "%s":
        # MySQL 默认 collation 大小写不敏感：base64 密文可能被误判相等
        # （DISTINCT 合并、UPDATE WHERE old 命中别的行）。用 BINARY 强制逐字节比较。
        cur.execute(f"SELECT DISTINCT BINARY `{column}` FROM `{table}` "
                    f"WHERE BINARY `{column}` LIKE {ph}", ("%:%:%",))
    else:
        cur.execute(f"SELECT DISTINCT `{column}` FROM `{table}` "
                    f"WHERE `{column}` LIKE {ph}", ("%:%:%",))
    out = []
    for (val,) in cur.fetchall() or []:
        if not val:
            continue
        if isinstance(val, (bytes, bytearray)):
            try:
                val = val.decode("utf-8")
            except Exception:
                continue
        got = _split_envelope(str(val))
        if not got:
            continue
        _prefix, body = got
        kid = body.split(":", 1)[0]
        if _is_legacy_kid(kid):
            out.append(str(val))
    return out


def _rewrap_json_value(raw: str, encrypt) -> dict | None:
    """把 JSON 列里内嵌的派生/dev 信封逐叶子重封。

    `raw` 的值本身不是信封（`_split_envelope` 会把它整串判成一个怪 kid 而跳过），
    所以这里解析 JSON、只改「长得像信封且 kid 在白名单里」的字符串叶子。

    返回 None = 不是 JSON / 没有任何可迁信封（该行不动）；
    返回 dict = {new, total, ready, kinds, new_kinds, undecodable, failed}，
    计数单位是**信封**（一行 UI 可能含多个），与标量列的语义对齐。
    """
    import json as _json

    try:
        obj = _json.loads(raw)
    except (TypeError, ValueError):
        return None
    stats = {"kinds": {}, "new_kinds": {}, "total": 0, "ready": 0,
             "undecodable": [], "failed": []}

    def walk(node):
        if isinstance(node, str):
            got = _split_envelope(node)
            if not got:
                return node
            prefix, body = got
            kid = body.split(":", 1)[0]
            if not _is_legacy_kid(kid):
                return node
            stats["total"] += 1
            stats["kinds"][kid] = stats["kinds"].get(kid, 0) + 1
            try:
                plain = _decrypt_envelope(body)
            except (ImportError, ModuleNotFoundError, _RingAccessError):
                # 缺依赖/密钥环访问失败不是「密钥不对」：必须让 main 大声失败
                raise
            except Exception:
                stats["undecodable"].append(kid)
                return node
            try:
                sealed = encrypt(plain)
            except Exception:
                stats["failed"].append(kid)
                return node
            new_kid = sealed.split(":", 1)[0]
            if _is_legacy_kid(new_kid):
                # 当前进程只会写派生/dev 密钥 → 不落库（先配独立 credential_keys）
                stats["failed"].append(new_kid)
                return node
            stats["new_kinds"][new_kid] = stats["new_kinds"].get(new_kid, 0) + 1
            stats["ready"] += 1
            return prefix + sealed

        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    new_obj = walk(obj)
    if not stats["total"]:
        return None
    stats["new"] = _json.dumps(new_obj, ensure_ascii=False, separators=(",", ":"))
    return stats


def _scan_json(conn, table: str, column: str, ph: str) -> list[str]:
    """JSON 列粗筛：SQL 只按「含冒号」取值，是否真有内嵌信封交给 JSON 解析判定。"""
    cur = conn.cursor()
    if ph == "%s":
        cur.execute(f"SELECT DISTINCT BINARY `{column}` FROM `{table}` "
                    f"WHERE BINARY `{column}` LIKE {ph}", ("%:%:%",))
    else:
        cur.execute(f"SELECT DISTINCT `{column}` FROM `{table}` "
                    f"WHERE `{column}` LIKE {ph}", ("%:%:%",))
    out = []
    for (v,) in cur.fetchall() or []:
        if not v:
            continue
        if isinstance(v, (bytes, bytearray)):
            try:
                v = v.decode("utf-8")
            except Exception:
                continue
        out.append(str(v))
    return out


def _manifest_covered_columns() -> dict[str, set[str]]:
    """MANIFEST 与 JSON_MANIFEST 覆盖的 (表 → 列集合)，供未登记扫描做差集。"""
    covered: dict[str, set[str]] = {}
    for table, columns in MANIFEST:
        covered.setdefault(table, set()).update(columns)
    for table, columns in JSON_MANIFEST:
        covered.setdefault(table, set()).update(columns)
    return covered


def _quote_ident(name: str) -> str:
    """反引号转义标识符；表/列名来自库元数据，不能假设本身不含反引号。"""
    return "`" + str(name).replace("`", "``") + "`"


def _is_textish_column_type(declared: str) -> bool:
    """是否文本型或 JSON 列；SQLite 未声明类型时按文本处理，避免漏掉可存信封的列。"""
    kind = (declared or "").strip().upper()
    if not kind:
        return True
    return any(marker in kind for marker in ("CHAR", "TEXT", "CLOB", "JSON", "STRING"))


def _is_excluded_unlisted_table(table: str) -> bool:
    """备份表（含旧版前缀）与内部表不参与未登记扫描。"""
    name = table.lower()
    return (name.startswith(_BACKUP_TABLE_PREFIX)
            or any(name.startswith(p) for p in _LEGACY_BACKUP_TABLE_PREFIXES)
            or name.startswith("sqlite_")
            or name in _INTERNAL_TABLES)


def _list_text_columns(conn, ph: str) -> dict[str, list[str]]:
    """当前库基表 → 文本/JSON 列（排除备份表、内部表与视图）。

    表/列名直接取库元数据（MySQL information_schema / SQLite sqlite_master + PRAGMA），
    不依赖 MANIFEST；这样清单没登记的表/列才会进入未登记扫描。
    """
    cur = conn.cursor()
    tables: dict[str, list[str]] = {}
    if ph == "%s":
        cur.execute(
            "SELECT c.table_name, c.column_name, c.data_type "
            "FROM information_schema.columns c "
            "INNER JOIN information_schema.tables t "
            "ON t.table_schema=c.table_schema AND t.table_name=c.table_name "
            "WHERE c.table_schema=DATABASE() AND t.table_type='BASE TABLE' "
            "ORDER BY c.table_name, c.ordinal_position")
        for row in cur.fetchall() or []:
            table = str(row[0] or "")
            column = str(row[1] or "")
            data_type = str(row[2] or "")
            if not table or _is_excluded_unlisted_table(table):
                continue
            bucket = tables.setdefault(table, [])
            if _is_textish_column_type(data_type):
                bucket.append(column)
        return tables

    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    names = [str(row[0]) for row in (cur.fetchall() or []) if row and row[0]]
    for table in names:
        if _is_excluded_unlisted_table(table):
            continue
        columns: list[str] = []
        cur.execute(f"PRAGMA table_info({_quote_ident(table)})")
        for row in cur.fetchall() or []:
            if len(row) < 3:
                continue
            column, declared = str(row[1] or ""), str(row[2] or "")
            if _is_textish_column_type(declared):
                columns.append(column)
        tables[table] = columns
    return tables


def _count_suspected_envelopes(raw: str) -> int:
    """一个单元格里疑似历史信封的个数：只判形态，不解密。

    形态与迁移支持的容器一致：裸信封、``enc:v1:`` 包装、JSON 字符串叶子；
    非 JSON 文本里把信封拼在子串中间不算（迁移本身也不会改它）。
    """
    got = _split_envelope(raw)
    if got and _is_legacy_kid(got[1].split(":", 1)[0]):
        return 1
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        return 0

    count = 0

    def walk(node) -> None:
        nonlocal count
        if isinstance(node, str):
            got_inner = _split_envelope(node)
            if got_inner and _is_legacy_kid(got_inner[1].split(":", 1)[0]):
                count += 1
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(obj)
    return count


def _scan_unlisted_column(conn, table: str, column: str, ph: str) -> int:
    """粗筛 + 精判统计一列的疑似历史信封数；只返回数量，不返回值。"""
    expr = (f"CAST({_quote_ident(column)} AS CHAR)" if ph == "%s"
            else f"CAST({_quote_ident(column)} AS TEXT)")
    where = " OR ".join(f"{expr} LIKE {ph}" for _ in _UNLISTED_LIKE_PATTERNS)
    cur = conn.cursor()
    cur.execute(
        f"SELECT {_quote_ident(column)} FROM {_quote_ident(table)} WHERE {where}",
        tuple(_UNLISTED_LIKE_PATTERNS))
    hits = 0
    for (value,) in cur.fetchall() or []:
        if not value:
            continue
        if isinstance(value, (bytes, bytearray)):
            try:
                value = value.decode("utf-8")
            except Exception:
                continue
        hits += _count_suspected_envelopes(str(value))
    return hits


def _scan_unlisted(conn) -> dict:
    """扫描未登记表列中的疑似历史信封。

    返回 ``{"sites": {(表, 列): 命中数}, "tables": 覆盖基表数, "columns": 扫描的未登记列数}``。
    命中数按信封计（JSON 一行多信封会贡献多个），与 MANIFEST 扫描的计数口径一致；
    只统计不输出值。
    """
    ph = _ph(conn)
    covered = _manifest_covered_columns()
    tables = _list_text_columns(conn, ph)
    sites: dict[tuple[str, str], int] = {}
    scanned_columns = 0
    for table, columns in tables.items():
        covered_columns = covered.get(table, set())
        for column in columns:
            if column in covered_columns:
                continue
            scanned_columns += 1
            count = _scan_unlisted_column(conn, table, column, ph)
            if count:
                sites[(table, column)] = count
    return {"sites": sites, "tables": len(tables), "columns": scanned_columns}


def _table_primary_key(conn, table: str, ph: str) -> str | None:
    """返回单列主键名；复合主键/无主键返回 None（走旧值匹配回退）。"""
    cur = conn.cursor()
    if ph == "%s":
        cur.execute(
            "SELECT column_name FROM information_schema.key_column_usage "
            "WHERE table_schema=DATABASE() AND table_name=%s "
            "AND constraint_name='PRIMARY' ORDER BY ordinal_position",
            (table,))
        cols = [str(row[0]) for row in (cur.fetchall() or []) if row and row[0]]
    else:
        cur.execute(f"PRAGMA table_info({_quote_ident(table)})")
        rows = []
        for row in (cur.fetchall() or []):
            if len(row) < 6:
                continue
            try:
                order = int(row[5] or 0)
            except (TypeError, ValueError):
                order = 0
            if order > 0:
                rows.append((order, str(row[1])))
        cols = [name for _order, name in sorted(rows)]
    return cols[0] if len(cols) == 1 else None


def _scan_keyed_rows(conn, table: str, column: str, ph: str,
                     *, json_column: bool = False):
    """扫描取 (单列主键 -> 历史信封旧值) 映射，供 apply 按主键更新。

    SQL 先用历史 kid 子串模式收窄，再在 Python 侧按信封形态（标量列）或
    JSON 叶子形态（JSON 列）过滤后才写入 pk_map；读取按
    ``_SCAN_FETCH_BATCH_SIZE`` 行 fetchmany 分批推进，避免大表上按全表行数
    保存非信封候选的主键内存。返回
    ``(pk_col, values, pk_map)``；无单列主键返回 ``None``（调用方回退
    ``_scan``/``_scan_json`` 的 DISTINCT 值路径）。
    """
    pk_col = _table_primary_key(conn, table, ph)
    if not pk_col:
        return None
    cur = conn.cursor()
    t_q = _quote_ident(table)
    c_q = _quote_ident(column)
    pk_q = _quote_ident(pk_col)
    col_expr = f"BINARY {c_q}" if ph == "%s" else c_q
    like_clause = " OR ".join(f"{col_expr} LIKE {ph}" for _ in _UNLISTED_LIKE_PATTERNS)
    select_expr = f"BINARY {c_q}" if ph == "%s" else c_q
    cur.execute(
        f"SELECT {pk_q}, {select_expr} FROM {t_q} "
        f"WHERE ({col_expr} LIKE {ph}) AND ({like_clause})",
        ("%:%:%",) + tuple(_UNLISTED_LIKE_PATTERNS))
    values: list[str] = []
    pk_map: dict[str, list] = {}
    while True:
        batch = cur.fetchmany(_SCAN_FETCH_BATCH_SIZE)
        if not batch:
            break
        for pk, val in batch:
            if val is None:
                continue
            if isinstance(val, (bytes, bytearray)):
                try:
                    val = val.decode("utf-8")
                except Exception:
                    continue
            raw = str(val)
            if not raw:
                continue
            if json_column:
                if not _json_has_legacy_envelope(raw):
                    continue
            elif not _is_legacy_scalar_envelope(raw):
                continue
            if isinstance(pk, (bytes, bytearray)):
                try:
                    pk = pk.decode("utf-8")
                except Exception:
                    pass
            if raw not in pk_map:
                pk_map[raw] = []
                values.append(raw)
            pk_map[raw].append(pk)
    return pk_col, values, pk_map


def _iter_plan_sites(conn, keyed: bool = False):
    """按 (表, 列) 逐站点产出迁移候选：减少一次性构造整库 plan 的内存峰值。

    yield: (site_key, stat, ready, undecodable, rewrite_failed)
      ready 项为 (table, col, old, new, new_kid, old_kid, pk_col, row_pks)；
      keyed=True（apply）时优先按单列主键扫描并按主键更新，无主键回退旧值匹配；
      单站点内一次装满后由调用方按 --batch-size 再切块备份/更新/提交。
    """
    from src.domains.mgmt.auth.credential_crypto import encrypt

    ph = _ph(conn)
    for table, columns in MANIFEST:
        cols = _existing(conn, table, columns)
        if not cols:
            continue
        for col in cols:
            pk_col = None
            pk_map = None
            keyed_scan = (_scan_keyed_rows(conn, table, col, ph)
                          if keyed else None)
            if keyed_scan is not None:
                pk_col, values, pk_map = keyed_scan
            else:
                values = _scan(conn, table, col, ph)
            if not values:
                continue
            ready, undecodable, rewrite_failed = [], [], []
            stat = {"total": len(values), "ready": 0, "undecodable": 0, "failed": 0,
                    "kinds": {}}
            for raw in values:
                got = _split_envelope(raw)
                if not got:
                    continue
                prefix, body = got
                kid = body.split(":", 1)[0]
                stat["kinds"][kid] = stat["kinds"].get(kid, 0) + 1
                try:
                    plain = _decrypt_envelope(body)
                except (ImportError, ModuleNotFoundError, _RingAccessError):
                    raise
                except Exception:
                    undecodable.append((table, col, kid))
                    stat["undecodable"] += 1
                    continue
                try:
                    sealed = encrypt(plain)
                except Exception:
                    rewrite_failed.append((table, col, kid))
                    stat["failed"] += 1
                    continue
                new_kid = sealed.split(":", 1)[0]
                if _is_legacy_kid(new_kid):
                    rewrite_failed.append((table, col, new_kid))
                    stat["failed"] += 1
                    continue
                ready.append((table, col, raw, prefix + sealed, new_kid, kid,
                              pk_col, pk_map.get(raw) if pk_col else None))
                stat["ready"] += 1
            yield f"{table}.{col}", stat, ready, undecodable, rewrite_failed

    for table, columns in JSON_MANIFEST:
        cols = _existing(conn, table, columns)
        if not cols:
            continue
        for col in cols:
            pk_col = None
            pk_map = None
            keyed_scan = (_scan_keyed_rows(conn, table, col, ph, json_column=True)
                          if keyed else None)
            if keyed_scan is not None:
                pk_col, values, pk_map = keyed_scan
            else:
                values = _scan_json(conn, table, col, ph)
            if not values:
                continue
            ready, undecodable, rewrite_failed = [], [], []
            stat = {"total": 0, "ready": 0, "undecodable": 0, "failed": 0,
                    "kinds": {}, "values": 0}
            for raw in values:
                got = _rewrap_json_value(raw, encrypt)
                if not got:
                    continue
                stat["total"] += got["total"]
                stat["ready"] += got["ready"]
                stat["undecodable"] += len(got["undecodable"])
                stat["failed"] += len(got["failed"])
                for k, n in got["kinds"].items():
                    stat["kinds"][k] = stat["kinds"].get(k, 0) + n
                undecodable.extend((table, col, k) for k in got["undecodable"])
                rewrite_failed.extend((table, col, k) for k in got["failed"])
                if got["ready"]:
                    ready.append((table, col, raw, got["new"],
                                  "+".join(sorted(got["new_kinds"])),
                                  "+".join(sorted(got["kinds"])),
                                  pk_col, pk_map.get(raw) if pk_col else None))
                    stat["values"] += 1
            yield f"{table}.{col}(json)", stat, ready, undecodable, rewrite_failed


def _plan(conn, collect_ready: bool = True) -> dict:
    """分类：可重封 / 解不开 / 重封失败；dry-run 与复核可 collect_ready=False 省内存。"""
    plan = {"ready": [], "undecodable": [], "rewrite_failed": [], "sites": {}}
    for site, stat, ready, undecodable, rewrite_failed in _iter_plan_sites(conn):
        plan["sites"][site] = stat
        if collect_ready:
            plan["ready"].extend(ready)
        plan["undecodable"].extend(undecodable)
        plan["rewrite_failed"].extend(rewrite_failed)
    return plan


def _pk_text(pk) -> str:
    """备份表 row_pk 的文本表示（保留原始主键值供回滚 SQL 使用）。"""
    if isinstance(pk, (bytes, bytearray)):
        try:
            return pk.decode("utf-8")
        except Exception:
            return repr(pk)
    return str(pk)


def _create_backup_table(conn) -> str:
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bak = f"{_BACKUP_TABLE_PREFIX}{ts}_{os.getpid()}"
    cur = conn.cursor()
    # A12：主键用 UUID（不用自增 id）；row_seq 仅为非唯一有序列，供键集分页排序。
    if _ph(conn) == "?":
        cur.execute(f"CREATE TABLE {bak} (bak_id VARCHAR(36) PRIMARY KEY, "
                    f"row_seq BIGINT NOT NULL, table_name VARCHAR(191), "
                    f"column_name VARCHAR(191), row_pk VARCHAR(191), old_value MEDIUMTEXT, "
                    f"new_value MEDIUMTEXT, backed_up_at VARCHAR(32))")
        cur.execute(f"CREATE INDEX idx_{bak}_row_seq ON {bak} (row_seq, bak_id)")
    else:
        cur.execute(f"CREATE TABLE {bak} (bak_id VARCHAR(36) PRIMARY KEY, "
                    f"row_seq BIGINT NOT NULL, table_name VARCHAR(191), "
                    f"column_name VARCHAR(191), row_pk VARCHAR(191), old_value MEDIUMTEXT, "
                    f"new_value MEDIUMTEXT, backed_up_at VARCHAR(32), "
                    f"KEY idx_row_seq (row_seq, bak_id))")
    conn.commit()
    return bak


def _insert_backup_rows(conn, bak: str, rows) -> int:
    if not rows:
        return 0
    cur = conn.cursor()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ph = _ph(conn)
    cur.execute(f"SELECT COALESCE(MAX(row_seq), 0) FROM {bak}")
    row = cur.fetchone()
    seq = int(row[0] or 0) if row else 0
    params = []
    for table, col, old, new, _nk, _ok, _pk_col, row_pks in rows:
        if row_pks:
            for pk in row_pks:
                seq += 1
                params.append((str(uuid.uuid4()), seq, table, col, _pk_text(pk), old, new, now))
        else:
            seq += 1
            params.append((str(uuid.uuid4()), seq, table, col, None, old, new, now))
    if not params:
        return 0
    cur.executemany(
        f"INSERT INTO {bak} (bak_id, row_seq, table_name, column_name, row_pk, "
        f"old_value, new_value, backed_up_at) "
        f"VALUES ({ph},{ph},{ph},{ph},{ph},{ph},{ph},{ph})",
        params,
    )
    return len(params)


def _update_sql(table: str, col: str, pk_col: str | None, ph: str) -> str:
    """统一拼 apply/rollback 的 UPDATE 方言；标识符统一经 ``_quote_ident`` 转义。"""
    t_q = _quote_ident(table)
    c_q = _quote_ident(col)
    match = f"BINARY {c_q}={ph}" if ph == "%s" else f"{c_q}={ph}"
    if pk_col:
        p_q = _quote_ident(pk_col)
        return f"UPDATE {t_q} SET {c_q}={ph} WHERE {p_q}={ph} AND {match}"
    return f"UPDATE {t_q} SET {c_q}={ph} WHERE {match}"

def _execute_update_batch(cur, sql: str, params: list[tuple], ph: str) -> int:
    """执行一批 UPDATE 并返回真实受影响行数。

    MySQL(pymysql) 的 executemany 对非 INSERT 语句逐条执行后只保留最后一条
    rowcount，直接累加会把一个桶的 N 行误报成 1 行；因此 MySQL 方言逐条
    execute 并按每条 rowcount 累加。SQLite executemany 返回总 rowcount，可保持
    单次调用；若驱动返回负数按 0 处理。
    """
    if not params:
        return 0
    if ph == "%s":
        total = 0
        for one in params:
            cur.execute(sql, one)
            total += max(int(getattr(cur, "rowcount", 0) or 0), 0)
        return total
    cur.executemany(sql, params)
    return max(int(getattr(cur, "rowcount", 0) or 0), 0)


def _update_ready_rows(conn, rows) -> int:
    """按 (table, col, 主键列) 分组执行 UPDATE。

    执行经 ``_execute_update_batch``：MySQL 逐条 execute 累计真实 rowcount，
    SQLite 用 executemany 的总 rowcount。单列主键表：``WHERE pk=? AND col=旧密文``
    （主键索引定位，避免逐条全表扫描；旧值条件保留并发写安全）。无单列主键时
    回退 ``WHERE col=旧密文`` 兼容旧行为。
    """
    changed = 0
    cur = conn.cursor()
    ph = _ph(conn)
    grouped: dict[tuple[str, str, str | None], list[tuple]] = {}
    for table, col, old, new, _nk, _ok, pk_col, row_pks in rows:
        if pk_col and row_pks:
            bucket = grouped.setdefault((table, col, pk_col), [])
            for pk in row_pks:
                bucket.append((new, pk, old))
        else:
            grouped.setdefault((table, col, None), []).append((new, old))
    for (table, col, pk_col), params in grouped.items():
        changed += _execute_update_batch(
            cur, _update_sql(table, col, pk_col, ph), params, ph)
    return changed


def _apply_stream(conn, batch_size: int = 500) -> dict:
    """逐站点扫描 → 按 batch_size 备份+更新+提交，避免整库 plan 同时驻留内存。"""
    if batch_size <= 0:
        raise ValueError("batch_size 必须为正整数")
    out = {"sites": {}, "ready_total": 0, "values_total": 0,
           "undecodable": [], "rewrite_failed": [],
           "changed": 0, "backup_table": None, "backed": 0}
    for site, stat, ready, undecodable, rewrite_failed in _iter_plan_sites(conn, keyed=True):
        out["sites"][site] = stat
        out["ready_total"] += stat["ready"]
        out["values_total"] += stat.get("values", stat["ready"])
        out["undecodable"].extend(undecodable)
        out["rewrite_failed"].extend(rewrite_failed)
        if not ready:
            continue
        if out["backup_table"] is None:
            out["backup_table"] = _create_backup_table(conn)
        for i in range(0, len(ready), batch_size):
            chunk = ready[i:i + batch_size]
            try:
                n_bak = _insert_backup_rows(conn, out["backup_table"], chunk)
                n_changed = _update_ready_rows(conn, chunk)
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            out["backed"] += n_bak
            out["changed"] += n_changed
            print(f"[011] 进度 {site}: batch={i // batch_size + 1} "
                  f"backup={out['backed']} rewrapped={out['changed']}")
    return out

_BACKUP_TABLE_RE = re.compile(r"^grape_t_rewrap_011_bak_[A-Za-z0-9_]+$")


def _rollback_from_backup(conn, backup_table: str, batch_size: int = 500) -> dict:
    """按备份表反向恢复：优先 row_pk + new_value 定位（主键索引），否则回退值匹配。

    只允许恢复 MANIFEST/JSON_MANIFEST 覆盖的表列；备份行缺 row_pk（旧版备份表）时
    走 ``WHERE BINARY col=new_value`` 兼容回滚。按 batch_size 批量提交并输出进度。
    """
    if batch_size <= 0:
        raise ValueError("batch_size 必须为正整数")
    if not _BACKUP_TABLE_RE.match(backup_table or ""):
        raise ValueError(
            "备份表名不合法：必须是 grape_t_rewrap_011_bak_<UTC>_<pid> 形式")
    bak_cols = _existing(conn, backup_table,
                         ["bak_id", "row_seq", "table_name", "column_name", "row_pk",
                          "old_value", "new_value"])
    missing = [c for c in ("table_name", "column_name", "old_value", "new_value")
               if c not in bak_cols]
    if missing:
        raise RuntimeError(
            f"备份表 {backup_table} 结构不完整，缺少列：{','.join(missing)}")
    has_pk = "row_pk" in bak_cols
    has_seq = "row_seq" in bak_cols and "bak_id" in bak_cols
    covered = _manifest_covered_columns()
    ph = _ph(conn)
    pk_cols: dict[str, str | None] = {}
    out = {"restored": 0, "processed": 0, "batches": 0}
    select_pk = "row_pk" if has_pk else "NULL"
    bak_q = _quote_ident(backup_table)
    if has_seq:
        # 新备份表主键为 UUID bak_id，row_seq 是有序非唯一列：按 (row_seq, bak_id)
        # 键集分页，避免 LIMIT/OFFSET 深分页与并列排序键翻页不稳定。
        base_sql = (
            f"SELECT bak_id, row_seq, table_name, column_name, {select_pk}, new_value, old_value "
            f"FROM {bak_q} WHERE (row_seq > {ph} OR (row_seq = {ph} AND bak_id > {ph})) "
            f"ORDER BY row_seq, bak_id LIMIT {ph}")
    else:
        # 旧版无 row_seq/bak_id 的备份表保留兼容窗口分页（新备份不生成）。
        base_sql = (
            f"SELECT table_name, column_name, {select_pk}, new_value, old_value "
            f"FROM {bak_q} ORDER BY table_name, column_name, {select_pk}, new_value, old_value "
            f"LIMIT {ph} OFFSET {ph}")
    offset = 0
    last_seq = 0
    last_id = ""
    while True:
        # 每批用独立读游标取完即关闭，再开写游标 UPDATE/commit：
        # MySQL 不会因读游标未消费完触发 commands out of sync，内存上界为 O(batch_size)。
        read_cur = conn.cursor()
        try:
            if has_seq:
                read_cur.execute(base_sql, (last_seq, last_seq, last_id, batch_size))
            else:
                read_cur.execute(base_sql, (batch_size, offset))
            rows = read_cur.fetchall() or []
        finally:
            try:
                read_cur.close()
            except Exception:
                pass
        if not rows:
            break
        if has_seq:
            last_id, last_seq = rows[-1][0], rows[-1][1]
        else:
            offset += len(rows)
        out["batches"] += 1
        grouped: dict[tuple[str, str, str | None], list[tuple]] = {}
        for row in rows:
            if has_seq:
                _bak_id, _row_seq, table, col, row_pk, new_val, old_val = row
            else:
                table, col, row_pk, new_val, old_val = row
            table = str(table or "")
            col = str(col or "")
            if not table or not col or col not in covered.get(table, set()):
                raise RuntimeError(
                    f"备份表含非受管表列：{table}.{col}（拒绝回滚）")
            if table not in pk_cols:
                pk_cols[table] = _table_primary_key(conn, table, ph)
            pk_col = pk_cols[table] if row_pk not in (None, "") else None
            if pk_col:
                grouped.setdefault((table, col, pk_col), []).append(
                    (old_val, row_pk, new_val))
            else:
                grouped.setdefault((table, col, None), []).append(
                    (old_val, new_val))
        write_cur = conn.cursor()
        for (table, col, pk_col), params in grouped.items():
            out["restored"] += _execute_update_batch(
                write_cur, _update_sql(table, col, pk_col, ph), params, ph)
        try:
            write_cur.close()
        except Exception:
            pass
        conn.commit()
        out["processed"] += len(rows)
        print(f"[011] 回滚进度: batch={out['batches']} processed={out['processed']} "
              f"restored={out['restored']}")
    return out


def _connect_for_rollback():
    """回滚只需连库 + 拓扑校验，不要求当前签发 kid/JWT_SECRET。"""
    dep_error = _preflight()
    if dep_error:
        print(f"[011] 依赖预检失败：{dep_error}", file=sys.stderr)
        return None, 2
    conn, db_error = _db_connection()
    if db_error:
        print(f"[011] {db_error}", file=sys.stderr)
        return None, 2
    try:
        _probe_mysql_topology(conn)
    except _TopologyError as e:
        print(f"[011] 数据库拓扑检查失败：{e}", file=sys.stderr)
        return conn, 2
    except Exception as e:  # noqa: BLE001
        print(f"[011] 数据库拓扑/连接检查失败：{type(e).__name__}: {e}", file=sys.stderr)
        return conn, 2
    return conn, None


def _db_connection():
    """取 session_manager 连接；导入/初始化失败归入依赖或连接错误（main 返回 2）。"""
    try:
        from src.kernel import session_manager
        return session_manager.db, ""
    except Exception as e:  # noqa: BLE001 - 缺 DB 驱动/连接失败统一映射退出 2
        return None, f"数据库连接初始化失败（依赖/连接错误）：{type(e).__name__}: {e}"


def _target_kid() -> str:
    """当前签发 kid（必须是非派生、材料独立的密钥，否则拒绝迁移）。

    家族名检查不够：``ck1:<sha256(JWT_SECRET)>`` / ``ck1:<内置 dev 公钥>`` 换个 kid 名
    仍与 JWT_SECRET 同源。这里复用 security_config 的公开材料校验（与启动门禁同源），
    命中即拒绝（main 转为 exit 2），通过前不会打印成功标记“（独立密钥）”。
    """
    from src.domains.mgmt.auth.credential_crypto import _get_current_key
    from src.kernel.security_config import credential_key_material_error_for
    kid, key = _get_current_key()
    kid = (kid or "").strip()
    if not kid or not re.fullmatch(r"[A-Za-z0-9_.-]+", kid):
        raise RuntimeError(
            "拒绝执行：当前签发 kid 为空或含非法字符（仅允许字母/数字/_/./-；"
            "credential_keys 须按 kid:base64-32B 规范化），请修正配置后重跑")
    if _is_legacy_kid(kid):
        raise RuntimeError(
            f"拒绝执行：当前签发 kid={kid} 属 dev/历史派生/hkdf2 家族，不能用它重封；"
            "请把独立 credential_keys kid 配置为签发密钥后重跑")
    material_error = credential_key_material_error_for(kid, key)
    if material_error:
        raise RuntimeError(
            f"拒绝执行：当前签发 kid={kid} 的密钥材料不独立（{material_error}）；"
            "不能用它与 JWT_SECRET/dev 公钥同源的密钥重封，请改用随机 32 字节"
            "独立 credential_keys 后重跑")
    return kid


def _preflight() -> str:
    """依赖预检：返回错误文本（空串=依赖齐备）。

    cryptography 缺失时不能进入扫描：每个信封都会在解密处抛 ImportError，被归入
    undecodable 后脚本还会以「无需变更」exit 0，把环境问题误诊为历史密钥不可解。
    """
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
    except Exception as e:  # noqa: BLE001 - 缺包/包损坏都按依赖不可用处理
        return (f"无法导入 cryptography（{type(e).__name__}: {e}）——请用已安装依赖的 "
                "Python 运行（如 .venv/bin/python3）；缺依赖时「解不开」不代表凭据不可恢复")
    return ""


def _residue_exit(accepted: bool) -> int:
    """残留不可解的退出码：显式接受才返回 0，否则 3（区别于可迁移残留的 1 / 失败的 2）。"""
    if accepted:
        print("[011] --accept-undecodable：已确认接受残留不可解信封")
        return 0
    print("[011] 仍有不可解残留：按「解不开」清单里的表.列(kid)重配凭据；"
          "确认接受残留后重跑并加 --accept-undecodable", file=sys.stderr)
    return 3


def _build_arg_parser():
    parser = argparse.ArgumentParser(
        description="011：把 JWT_SECRET 派生/dev 密钥封的凭据信封重封到独立 credential_keys"
                    "（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不改数据（默认）")
    parser.add_argument("--apply", action="store_true", help="备份后改写")
    parser.add_argument("--rollback", metavar="BACKUP_TABLE",
                        help="按本脚本生成的备份表反向恢复（优先 row_pk 主键定位；默认连当前域库）")
    parser.add_argument("--accept-undecodable", action="store_true",
                        help="apply 后仍有不可解残留时也返回 0（默认返回 3）")
    parser.add_argument("--no-scan-unlisted", action="store_true",
                        help="跳过未登记表列疑似信封扫描（默认扫描；跳过则不证明覆盖完整）")
    parser.add_argument("--accept-unlisted", action="store_true",
                        help="未登记表列命中疑似历史信封时仍继续（默认报告并返回 2）")
    parser.add_argument("--batch-size", type=int, default=_DEFAULT_BATCH_SIZE,
                        help=f"--apply/--rollback 时每批备份+更新/回滚+提交的行数（默认 {_DEFAULT_BATCH_SIZE}）")
    return parser


def _validate_cli_args(args) -> int | None:
    if args.batch_size <= 0:
        print("[011] --batch-size 必须为正整数", file=sys.stderr)
        return 2
    if args.apply and args.dry_run:
        print("[011] --dry-run 与 --apply 不能同时给", file=sys.stderr)
        return 2
    if getattr(args, "rollback", None):
        if args.apply or args.dry_run:
            print("[011] --rollback 不能与 --apply/--dry-run 同时给", file=sys.stderr)
            return 2
        if not _BACKUP_TABLE_RE.match(args.rollback):
            print("[011] --rollback 表名必须为 grape_t_rewrap_011_bak_<UTC>_<pid> 形式",
                  file=sys.stderr)
            return 2
    return None


def _connect_and_validate_target(args):
    """依赖 → DB → 拓扑 → JWT_SECRET 提示 → 目标签发 kid；返回 (conn, kid, err_code)。"""
    dep_error = _preflight()
    if dep_error:
        print(f"[011] 依赖预检失败：{dep_error}", file=sys.stderr)
        return None, "", 2
    conn, db_error = _db_connection()
    if db_error:
        print(f"[011] {db_error}", file=sys.stderr)
        return None, "", 2
    backend = os.environ.get("DEVOPS_DB_BACKEND", "").lower()
    target = (f"mysql {os.environ.get('DEVOPS_DB_HOST', '?')}:"
              f"{os.environ.get('DEVOPS_DB_PORT', '3306')}/"
              f"{os.environ.get('DEVOPS_DB_NAME', '?')}") if backend == "mysql" else \
             os.environ.get("DEVOPS_DB_PATH") or "<session default>"
    print(f"[011] 目标库: {target}")
    try:
        topology = _probe_mysql_topology(conn)
    except _TopologyError as e:
        print(f"[011] 数据库拓扑检查失败：{e}", file=sys.stderr)
        return conn, "", 2
    except Exception as e:  # noqa: BLE001 - DB 连接/元数据异常按依赖/连接失败退出 2
        print(f"[011] 数据库拓扑/连接检查失败：{type(e).__name__}: {e}", file=sys.stderr)
        return conn, "", 2
    if topology == "bare":
        print("[011] MySQL 拓扑：按域单库裸表（脚本内部固定 GRAPE_SCHEMA_MODE=0，无需手工设置）")
    if not os.environ.get("JWT_SECRET"):
        print("[011] 本进程环境里没有 JWT_SECRET：历史 derived 信封会全部判为解不开，"
              "请先 `set -a && . /etc/grape/grape.env && set +a`。"
              "注意 security.json 的 jwt.secret_keys 不参与本脚本（历史派生用的是哪一份"
              "无从判断），此时 `解不开 N` 不等于「换过密钥」，不能据此判定凭据损坏。",
              file=sys.stderr)
    try:
        kid = _target_kid()
    except Exception as e:
        print(f"[011] 当前签发密钥不可用：{type(e).__name__}: {e}", file=sys.stderr)
        return conn, "", 2
    if _is_legacy_kid(kid):
        print(f"[011] 拒绝执行：当前签发 kid={kid} 仍属派生/dev 密钥"
              "（先按脚本头部第 1 步在 security.json 配置独立 credential_keys）", file=sys.stderr)
        return conn, "", 2
    print(f"[011] 目标签发 kid={kid}（独立密钥）")
    return conn, kid, None


def _scan_unlisted_checked(conn, args):
    """未登记扫描门禁；返回 (unlisted_hits, scan_skipped, err_code)。"""
    scan_skipped = bool(args.no_scan_unlisted)
    if scan_skipped:
        print("[011] 未登记表列扫描：--no-scan-unlisted 已跳过（本次结果不证明覆盖完整）")
        return 0, True, None
    try:
        unlisted = _scan_unlisted(conn)
    except Exception as e:
        print(f"[011] 未登记表列扫描失败：{type(e).__name__}: {e}；"
              "无法证明覆盖完整（排查后重跑，或显式 --no-scan-unlisted）", file=sys.stderr)
        return 0, False, 2
    unlisted_hits = sum(unlisted["sites"].values())
    print(f"[011] 未登记表列扫描：覆盖 {unlisted['tables']} 个基表，"
          f"扫描 {unlisted['columns']} 个未登记文本/JSON 列；"
          f"疑似历史信封命中 {unlisted_hits} 处")
    for (table, column), count in sorted(unlisted["sites"].items()):
        print(f"     {table}.{column}={count}")
    if unlisted_hits and not args.accept_unlisted:
        preview = ", ".join(f"{t}.{c}={n}"
                            for (t, c), n in sorted(unlisted["sites"].items()))
        print("[011] 未登记表列仍含疑似历史信封（覆盖不完整，不能据此认定迁移后与 "
              "JWT_SECRET 脱钩）：先补 MANIFEST/JSON_MANIFEST 或排查清理后重跑，"
              "确认接受后加 --accept-unlisted", file=sys.stderr)
        print(f"[011] 命中清单: {preview}", file=sys.stderr)
        return unlisted_hits, False, 2
    if unlisted_hits:
        print("[011] --accept-unlisted：未登记命中已显式接受，继续按 MANIFEST 迁移")
    return unlisted_hits, False, None


def _plan_or_apply(conn, args):
    """执行 plan 或流式 apply；返回 (plan, values_n, n, backup_table, applied, err_code)。"""
    if args.apply:
        try:
            applied = _apply_stream(conn, args.batch_size)
        except Exception as e:  # noqa: BLE001 - 备份/改写 DB 异常按失败退出 2
            print(f"[011] 备份/重封阶段数据库错误：{type(e).__name__}: {e}；"
                  "部分数据可能已提交，请停写复核后重跑", file=sys.stderr)
            return None, 0, 0, None, None, 2
        plan = {
            "sites": applied["sites"],
            "ready": [],
            "undecodable": applied["undecodable"],
            "rewrite_failed": applied["rewrite_failed"],
        }
        return plan, applied["values_total"], applied["changed"], applied["backup_table"], applied, None
    try:
        plan = _plan(conn, collect_ready=False)
    except Exception as e:  # noqa: BLE001 - DB 查询异常按连接/依赖失败退出 2
        print(f"[011] 计划阶段数据库错误：{type(e).__name__}: {e}", file=sys.stderr)
        return None, 0, 0, None, None, 2
    values_n = sum(s.get("values", s["ready"]) for s in plan["sites"].values())
    return plan, values_n, 0, None, None, None


def _print_plan(plan, values_n) -> tuple[int, int]:
    total = sum(s["total"] for s in plan["sites"].values())
    ready_n = sum(s["ready"] for s in plan["sites"].values())
    print(f"[011] 命中派生/dev 信封 {total} 个；可重封 {ready_n} 个"
          f"（涉及 {values_n} 处值）；"
          f"解不开 {len(plan['undecodable'])}；重封失败 {len(plan['rewrite_failed'])}")
    for site, stat in sorted(plan["sites"].items()):
        _extra = f" values={stat['values']}" if "values" in stat else ""
        print(f"     {site}: total={stat['total']} ready={stat['ready']} "
              f"undecodable={stat['undecodable']} failed={stat['failed']}"
              f"{_extra} kids={stat['kinds']}")
    if plan["undecodable"]:
        preview = ", ".join(f"{t}.{c}({k})" for t, c, k in plan["undecodable"][:10])
        print(f"[011] 解不开（保持原样，需重配凭据）: {preview}", file=sys.stderr)
    if plan["rewrite_failed"]:
        preview = ", ".join(f"{t}.{c}({k})" for t, c, k in plan["rewrite_failed"][:10])
        print(f"[011] 重封失败（保持原样）: {preview}", file=sys.stderr)
    return total, ready_n


def _verify_after_apply(conn, n, unlisted_hits, scan_skipped, args) -> int:
    try:
        left = _plan(conn, collect_ready=False)
    except Exception as e:  # noqa: BLE001 - 复核查询异常按连接失败退出 2
        print(f"[011] 复核阶段数据库错误：{type(e).__name__}: {e}；请重跑完成复核",
              file=sys.stderr)
        return 2
    left_total = sum(s["total"] for s in left["sites"].values())
    left_undecodable = len(left["undecodable"])
    print(f"[011] 复核：剩余派生/dev 信封 {left_total} 条"
          f"（其中不可解 {left_undecodable} 条、重封失败 {len(left['rewrite_failed'])} 条）")
    if left_total > left_undecodable:
        print("[011] 警告：仍有可迁移的信封残留（并发写入？重跑本脚本）", file=sys.stderr)
        return 1
    if left_undecodable:
        print(f"[011] 已迁移 {n} 条（UPDATE 命中行数）；"
              f"残留不可解 {left_undecodable} 个（需重配凭据）")
        return _residue_exit(args.accept_undecodable)
    if unlisted_hits:
        print(f"[011] 自检通过（MANIFEST 范围）：无未迁移的派生/dev 信封；"
              f"未登记表列仍有 {unlisted_hits} 处疑似历史信封（--accept-unlisted 已接受）")
    elif scan_skipped:
        print("[011] MANIFEST 范围迁移完成：无未迁移的派生/dev 信封；未登记表列扫描已跳过"
              "（--no-scan-unlisted），覆盖未证明——不能据此认定与 JWT_SECRET 完全脱钩")
    else:
        print("[011] 自检通过：无未迁移的派生/dev 信封")
    return 0


def _run_noop_apply(plan, unlisted_hits, scan_skipped, args) -> int:
    if plan["undecodable"]:
        print(f"[011] 无需迁移（仍有不可解残留 {len(plan['undecodable'])} 个）；"
              f"残留不可解 {len(plan['undecodable'])} 个（需重配凭据），本次未改数据")
        return _residue_exit(args.accept_undecodable)
    if unlisted_hits:
        print(f"[011] MANIFEST 范围无需变更；未登记表列仍有 {unlisted_hits} 处疑似历史信封"
              "（--accept-unlisted 已接受）")
    elif scan_skipped:
        print("[011] MANIFEST 范围无需变更；未登记表列扫描已跳过（--no-scan-unlisted），"
              "覆盖未证明")
    else:
        print("[011] 无需变更")
    return 0


def main(argv=None) -> int:
    args = _build_arg_parser().parse_args(argv)
    err = _validate_cli_args(args)
    if err is not None:
        return err
    if getattr(args, "rollback", None):
        conn, err = _connect_for_rollback()
        if err is not None:
            return err
        try:
            stats = _rollback_from_backup(conn, args.rollback, args.batch_size)
        except Exception as e:  # noqa: BLE001 - 回滚失败按依赖/DB/输入错误退出 2
            print(f"[011] 回滚失败：{type(e).__name__}: {e}", file=sys.stderr)
            return 2
        print(f"[011] 已按备份表 {args.rollback} 恢复 {stats['restored']} 条"
              f"（处理备份行 {stats['processed']}，批次数 {stats['batches']}）")
        return 0
    conn, _kid, err = _connect_and_validate_target(args)
    if err is not None:
        return err
    unlisted_hits, scan_skipped, err = _scan_unlisted_checked(conn, args)
    if err is not None:
        return err
    plan, values_n, n, backup_table, applied, err = _plan_or_apply(conn, args)
    if err is not None:
        return err
    _total, ready_n = _print_plan(plan, values_n)
    if plan["rewrite_failed"] and ready_n == 0:
        print("[011] 存在重封失败且无可迁移项，请先排查失败原因", file=sys.stderr)
        return 2
    if not args.apply:
        print("[011] dry-run 结束（未改数据）。加 --apply 执行。")
        return 0
    if ready_n == 0:
        return _run_noop_apply(plan, unlisted_hits, scan_skipped, args)
    if backup_table:
        print(f"[011] 已备份 {applied['backed']} 条旧/新值 → {backup_table}")
        print(f"[011] 备份表用于回滚，确认无需回滚后可手动 DROP TABLE {backup_table}")
    print(f"[011] 已重封 {n} 条（UPDATE 命中行数）")
    return _verify_after_apply(conn, n, unlisted_hits, scan_skipped, args)

if __name__ == "__main__":
    raise SystemExit(main())