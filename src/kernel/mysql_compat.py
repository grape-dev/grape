import json
import os
import re
import socket
import threading
import time
import weakref

from src.kernel.config import log

_DB_PING_IDLE_SECONDS = float(os.environ.get("DB_PING_IDLE_SECONDS", "5"))
_DB_PING_TIMEOUT_SECONDS = float(os.environ.get("DB_PING_TIMEOUT_SECONDS", "3"))
_DB_READ_TIMEOUT = int(os.environ.get("DB_READ_TIMEOUT", "120"))
_DB_WRITE_TIMEOUT = int(os.environ.get("DB_WRITE_TIMEOUT", "120"))
_DB_TCP_KEEPALIVE = os.environ.get("DB_TCP_KEEPALIVE", "1").lower() in ("1", "true", "yes")

_DB_POOL_WAIT_TIMEOUT = float(os.environ.get("DB_POOL_WAIT_TIMEOUT", "15"))
_DB_POOL_WARN_WAIT = float(os.environ.get("DB_POOL_WARN_WAIT", "3"))
_DB_INSTANCES: "weakref.WeakSet" = weakref.WeakSet()

_READ_ONLY_LEADING = ("SELECT", "SHOW", "PRAGMA", "DESCRIBE", "DESC", "EXPLAIN", "WITH")


def _strip_sql_leading_noise(sql: str) -> str:
    s = (sql or "").lstrip()
    while True:
        if s.startswith("--") or s.startswith("#"):
            nl = s.find("\n")
            s = "" if nl < 0 else s[nl + 1:].lstrip()
            continue
        if s.startswith("/*"):
            end = s.find("*/")
            s = "" if end < 0 else s[end + 2:].lstrip()
            continue
        return s


def _is_read_only_statement(sql: str) -> bool:
    head = _strip_sql_leading_noise(sql)
    if not head:
        return False
    tok = re.split(r"[\s(]", head, 1)[0].upper()
    return tok in _READ_ONLY_LEADING


_WRITE_TARGET_RE = r"(?P<table>[^\s(,;]+)"
_ISSUE_ROW_WRITE_RE = re.compile(
    r"^(?:INSERT\s+(?:IGNORE\s+|OR\s+\w+\s+)?INTO|REPLACE\s+INTO|DELETE\s+FROM)\s+"
    + _WRITE_TARGET_RE,
    re.IGNORECASE)
_ISSUE_UPDATE_RE = re.compile(
    r"^UPDATE\s+" + _WRITE_TARGET_RE, re.IGNORECASE)
_ISSUE_STATUS_SET_RE = re.compile(r"\bstatus\s*=", re.IGNORECASE)
_ISSUE_STAGE_SET_RE = re.compile(r"\bstage\s*=", re.IGNORECASE)
_SCHEMA_TABLE_PREFIXES = ("rt_", "mgmt_", "ins_")


def _logical_table_name(token: str) -> str:
    name = (token or "").strip()
    if not name:
        return ""
    if "." in name:
        name = name.rsplit(".", 1)[-1]
    name = name.strip().strip("`\"[]").strip().lower()
    for _prefix in _SCHEMA_TABLE_PREFIXES:
        if name.startswith(_prefix):
            return name[len(_prefix):]
    return name


def _is_issue_status_write(sql: str) -> bool:
    head = _strip_sql_leading_noise(sql)
    if not head:
        return False
    m = _ISSUE_ROW_WRITE_RE.match(head)
    if m and _logical_table_name(m.group("table")) == "issue":
        return True
    m = _ISSUE_UPDATE_RE.match(head)
    if m and _logical_table_name(m.group("table")) == "issue":
        return bool(_ISSUE_STATUS_SET_RE.search(head) or _ISSUE_STAGE_SET_RE.search(head))
    return False


def release_all_thread_connections() -> int:
    n = 0
    for inst in list(_DB_INSTANCES):
        try:
            if inst.release_thread_connection():
                n += 1
        except Exception:
            pass
    return n


def pool_stats_all() -> list:
    out = []
    for inst in list(_DB_INSTANCES):
        try:
            out.append(inst.pool_stats())
        except Exception:
            pass
    return out


def _enable_tcp_keepalive(conn) -> None:
    if not _DB_TCP_KEEPALIVE:
        return
    sock = getattr(conn, "_sock", None)
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for opt, val in (("TCP_KEEPIDLE", int(os.environ.get("DB_TCP_KEEPIDLE", "60"))),
                         ("TCP_KEEPINTVL", int(os.environ.get("DB_TCP_KEEPINTVL", "10"))),
                         ("TCP_KEEPCNT", int(os.environ.get("DB_TCP_KEEPCNT", "3")))):
            if hasattr(socket, opt):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
    except Exception as e:
        log.debug(f"mysql_compat: enable tcp keepalive failed: {e}")


def _require_pymysql():
    """按需导入 PyMySQL；缺失时给出明确安装提示。"""
    try:
        import pymysql
    except ImportError as exc:
        raise ImportError(
            "PyMySQL is required for the MySQL backend but is not installed. "
            'Install it with: pip install "pymysql>=1.1" or pip install -e ".[mysql]"'
        ) from exc
    return pymysql


def __getattr__(name):
    if name == "pymysql":
        return _require_pymysql()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _pymysql_connect(**kwargs):
    conn = _require_pymysql().connect(**kwargs)
    _enable_tcp_keepalive(conn)
    try:
        set_server_version(conn.get_server_info())
    except Exception as e:
        log.debug(f"mysql_compat: read server version failed: {e}")
    return conn


_DB_BACKEND_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "configs", "db-backend.json"
)


def load_db_backend_config() -> dict:
    default = {"backend": "sqlite", "mysql": {}}
    try:
        if os.path.exists(_DB_BACKEND_CONFIG_PATH):
            with open(_DB_BACKEND_CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f) or {}
            return {
                "backend": str(cfg.get("backend", "sqlite")).lower(),
                "mysql": cfg.get("mysql") or {},
            }
    except Exception:
        pass
    return default


_DB_BACKEND_CACHE: dict = {"entry": None}


def get_db_backend() -> str:
    env = os.environ.get("DEVOPS_DB_BACKEND", "").lower()
    if env in ("mysql", "rds", "1", "true"):
        return "mysql"
    if env in ("sqlite", "0", "false"):
        return "sqlite"
    path = _DB_BACKEND_CONFIG_PATH
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        mtime = None
    key = (path, mtime)
    entry = _DB_BACKEND_CACHE["entry"]
    if entry and entry[0] == key and entry[1] is not None:
        return entry[1]
    value = load_db_backend_config().get("backend", "sqlite")
    _DB_BACKEND_CACHE["entry"] = (key, value)
    return value


def mysql_config() -> dict:
    cfg = load_db_backend_config().get("mysql") or {}
    url = os.environ.get("DEVOPS_DB_URL", "")
    if url:
        m = re.match(r"mysql://([^:]+):([^@]*)@([^:/]+):?(\d+)?/([^?]+)", url)
        if m:
            user, pwd, host, port, name = m.groups()
            return {
                "host": host,
                "port": int(port or 3306),
                "user": user,
                "password": pwd,
                "database": name,
                "charset": "utf8mb4",
            }
    return {
        "host": os.environ.get("DEVOPS_DB_HOST", cfg.get("host", "127.0.0.1")),
        "port": int(os.environ.get("DEVOPS_DB_PORT", cfg.get("port", 3306))),
        "user": os.environ.get("DEVOPS_DB_USER", cfg.get("user", "grape")),
        "password": os.environ.get("DEVOPS_DB_PASSWORD", cfg.get("password", "")),
        "database": os.environ.get("DEVOPS_DB_NAME", cfg.get("database", "grape_db")),
        "charset": "utf8mb4",
    }



_INSERT_VALUES_RE = re.compile(
    r"^(.*?\bINTO\s+[^\s(]+\s*\([^)]*\)\s*VALUES\s*)(.*?)(\s*(?:ON\s+DUPLICATE\s+KEY\s+UPDATE\b.*)?)$",
    re.IGNORECASE | re.DOTALL)
_PLACEHOLDER_ROW_RE = re.compile(
    r"^\(\s*(?:\?|%s)(?:\s*,\s*(?:\?|%s))*\s*\)$")


def _is_placeholder_row(value: str) -> bool:
    return bool(_PLACEHOLDER_ROW_RE.match(str(value or "").strip()))


_PRAGMA_TABLE_INFO_RE = re.compile(
    r"^\s*PRAGMA\s+table_info\(\s*([`\"']?)((?:\w+\.)?\w+)\1\s*\)\s*$", re.I)


def _schema_scope(name: str) -> tuple[str, tuple]:
    """把 ``[schema.]table`` 换成 information_schema 的定位条件。

    统一 Schema 拓扑下 ``qualify_sql`` 会把表名限定成 ``<schema>.<table>``，目标表
    不在连接默认库里，继续拿 ``DATABASE()`` 过滤会一条也查不到——调用方据此判定
    「列/索引不存在」，于是重复执行 ALTER / CREATE，撞 1060 duplicate column。
    """
    raw = str(name or "").strip().strip("`\"'")
    if "." in raw:
        schema, tbl = raw.split(".", 1)
        return "TABLE_SCHEMA=%s", (schema.strip("`\"'"),)
    return "TABLE_SCHEMA=DATABASE()", ()


_SQLITE_MASTER_NAME_RE = re.compile(
    r"^\s*SELECT\s+name\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s*$", re.I
)
_SQLITE_MASTER_NAME_PARAM_RE = re.compile(
    r"^\s*SELECT\s+name\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s+AND\s+name\s*=\s*\?\s*$", re.I
)
_SQLITE_MASTER_SQL_RE = re.compile(
    r"^\s*SELECT\s+sql\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s+AND\s+name\s*=\s*['\"]([\w]+)['\"]\s*$",
    re.I,
)
_CREATE_UNIQUE_INDEX_RE = re.compile(
    r"^\s*CREATE\s+UNIQUE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)\s+ON\s+(\w+)\s*\((.+)\)\s*$", re.I
)
_CREATE_INDEX_RE = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)\s+ON\s+(\w+)\s*\((.+?)\)\s*(?:WHERE\s+(.+))?\s*$", re.I
)
_CREATE_INDEX_HEAD_RE = re.compile(r"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\b", re.I)
_CREATE_INDEX_WHERE_RE = re.compile(r"\bWHERE\b", re.I)

CHAT_CONV_PARTIAL_UNIQUE_INDEX = "idx_chat_conv_repo_issue"
CHAT_CONV_DEDUPE_COLUMN = "conv_dedupe_key"
CHAT_CONV_DEDUPE_EXPRESSION = (
    "CASE WHEN issue_number > 0 AND repo_key <> '' AND conv_type = 'task' "
    "THEN CONCAT(user_id, '|', repo_key, '|', issue_number) ELSE NULL END"
)
CHAT_CONV_DEDUPE_COLUMN_DDL = (
    f"`{CHAT_CONV_DEDUPE_COLUMN}` VARCHAR(768) "
    f"GENERATED ALWAYS AS ({CHAT_CONV_DEDUPE_EXPRESSION}) VIRTUAL"
)
_PRAGMA_IGNORE_RE = re.compile(
    r"^\s*PRAGMA\s+(journal_mode|busy_timeout|synchronous|foreign_keys|locking_mode|cache_size|wal_autocheckpoint|temp_store)",
    re.I,
)
_PRAGMA_INDEX_LIST_RE = re.compile(r"^\s*PRAGMA\s+index_list\(\s*([`\"'\w.]+)\s*\)\s*$", re.I)
_PRAGMA_INDEX_INFO_RE = re.compile(r"^\s*PRAGMA\s+index_info\(\s*([`\"'\w]+)\s*\)\s*$", re.I)
_CONCAT_RE = re.compile(r"'gitcode:'\s*\|\|\s*([A-Za-z_][A-Za-z0-9_.]*)")

_LIT_CONCAT_RE = re.compile(r"'((?:[^'\\]|\\.)*)'\s*\|\|\s*([A-Za-z_][A-Za-z0-9_.]*)")

_TEXT_DEFAULT_EXPRESSION = "expression"
_TEXT_DEFAULT_LITERAL = "literal"
_TEXT_DEFAULT_STRIP = "strip"
_TEXT_DEFAULT_MARIADB_SINCE = (10, 2, 1)
_TEXT_DEFAULT_MYSQL_SINCE = (8, 0, 13)
_TEXT_DEFAULT_MODE = _TEXT_DEFAULT_EXPRESSION
_VERSION_HEAD_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_MARIADB_COMPAT_PREFIX = "5.5.5-"


def text_default_mode_for(server_info: str) -> str:
    info = (server_info or "").strip()
    is_mariadb = "mariadb" in info.lower()
    if is_mariadb and info.startswith(_MARIADB_COMPAT_PREFIX):
        info = info[len(_MARIADB_COMPAT_PREFIX):]
    match = _VERSION_HEAD_RE.match(info)
    if not match:
        return _TEXT_DEFAULT_EXPRESSION
    ver = tuple(int(p) for p in match.groups())
    if is_mariadb:
        return _TEXT_DEFAULT_LITERAL if ver >= _TEXT_DEFAULT_MARIADB_SINCE else _TEXT_DEFAULT_STRIP
    return _TEXT_DEFAULT_EXPRESSION if ver >= _TEXT_DEFAULT_MYSQL_SINCE else _TEXT_DEFAULT_STRIP


def text_default_mode() -> str:
    return _TEXT_DEFAULT_MODE


def text_default_supported() -> bool:
    return _TEXT_DEFAULT_MODE != _TEXT_DEFAULT_STRIP


def set_server_version(server_info: str) -> None:
    global _TEXT_DEFAULT_MODE
    mode = text_default_mode_for(server_info)
    if mode == _TEXT_DEFAULT_MODE:
        return
    _TEXT_DEFAULT_MODE = mode
    if mode == _TEXT_DEFAULT_LITERAL:
        log.warning(f"mysql_compat: server '{server_info}' → TEXT 默认值形态={mode}"
                    "（MariaDB 用字面量 DEFAULT 'x'，不产出表达式语法）")
    elif mode == _TEXT_DEFAULT_STRIP:
        log.warning(f"mysql_compat: server '{server_info}' → TEXT 默认值形态={mode}"
                    "（该版本两种默认值形态皆拒；NOT NULL 列由 INSERT 显式补列兜底）")


def _text_default_clause(literal: "str | None", number: "str | None") -> str:
    mode = text_default_mode()
    if mode == _TEXT_DEFAULT_STRIP:
        return ""
    value = f"'{literal}'" if literal is not None else f"'{number}'"
    return f" DEFAULT ({value})" if mode == _TEXT_DEFAULT_EXPRESSION else f" DEFAULT {value}"


_COL_TEXT_PK_RE = re.compile(r"^(\s*)([`\"\w]+)\s+TEXT(\s+NOT\s+NULL)?\s+PRIMARY\s+KEY\b", re.I)
_COL_TEXT_DEFAULT_RE = re.compile(
    r"^(\s*)([`\"\w]+)\s+(?:MEDIUMTEXT|LONGTEXT|TEXT)\s+NOT\s+NULL\s+DEFAULT\s+'((?:[^'\\]|\\.)*)'(?=[,\s)]|$)", re.I
)
_COL_TEXT_DEFAULT2_RE = re.compile(
    r"^(\s*)([`\"\w]+)\s+(?:MEDIUMTEXT|LONGTEXT|TEXT)\s+DEFAULT\s+'((?:[^'\\]|\\.)*)'(?=[,\s)]|$)", re.I
)
_COL_TEXT_DEFAULT_NUM_RE = re.compile(
    r"^(\s*)([`\"\w]+)\s+((?:MEDIUMTEXT|LONGTEXT|TEXT)\s+(?:NOT\s+NULL\s+)?DEFAULT\s+)(-?\d+)(?=[,\s)]|$)", re.I
)
_COL_INT_PK_AUTOINC_RE = re.compile(
    r"^(\s*)([`\"\w]+)\s+INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.I
)
_COL_DATETIME_DEFAULT_RE = re.compile(
    r"(datetime\('now'\))", re.I
)


def _split_create_columns(body: str) -> list[str]:
    cols, depth, cur, in_str = [], 0, "", None
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if in_str:
            cur += ch
            if ch == in_str and body[i - 1:i] != "\\":
                in_str = None
            i += 1
            continue
        if ch in "'\"":
            in_str = ch
            cur += ch
        elif ch == "-" and body[i:i + 2] == "--":
            j = body.find("\n", i)
            if j == -1:
                break
            cur += " "
            i = j
            continue
        elif ch == "(":
            depth += 1
            cur += ch
        elif ch == ")":
            depth -= 1
            cur += ch
        elif ch == "," and depth == 0:
            cols.append(cur.strip())
            cur = ""
        else:
            cur += ch
        i += 1
    if cur.strip():
        cols.append(cur.strip())
    return cols


def _ensure_chat_conv_partial_unique(raw_cursor, tbl: str, idx: str) -> None:
    raw_cursor.execute(
        "SELECT COUNT(*) FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (tbl, CHAT_CONV_DEDUPE_COLUMN),
    )
    row = raw_cursor.fetchone()
    if not int((row[0] if row else 0) or 0):
        try:
            raw_cursor.execute(
                f"ALTER TABLE `{tbl}` ADD COLUMN {CHAT_CONV_DEDUPE_COLUMN_DDL}")
        except Exception as e:
            msg = str(e)
            if not ("1060" in msg or "Duplicate column" in msg):
                raise
    raw_cursor.execute(
        "SELECT COLUMN_NAME FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s "
        "ORDER BY SEQ_IN_INDEX",
        (tbl, idx),
    )
    existing = [r[0] for r in (raw_cursor.fetchall() or [])]
    if existing and existing != [CHAT_CONV_DEDUPE_COLUMN]:
        log.warning(
            "mysql_compat: %s on %s is still full-column unique %s; "
            "run scripts/migrations/010_chat_conv_partial_unique_mysql.py "
            "--apply to converge to %s",
            idx, tbl, existing, CHAT_CONV_DEDUPE_COLUMN)
        return
    if not existing:
        try:
            raw_cursor.execute(
                f"CREATE UNIQUE INDEX `{idx}` ON `{tbl}` "
                f"(`{CHAT_CONV_DEDUPE_COLUMN}`)")
        except Exception as e:
            msg = str(e)
            if not ("1061" in msg or "Duplicate key name" in msg):
                raise


def execute_create_index_if_not_exists(raw_cursor, sql: str) -> bool:
    m = _CREATE_INDEX_RE.match(sql)
    if not m:
        return False
    mh = _CREATE_INDEX_HEAD_RE.match(sql)
    unique = "UNIQUE " if (mh and mh.group(1)) else ""
    idx, tbl, cols = m.group(1), m.group(2), m.group(3)
    where = m.group(4)
    if unique and where:
        if idx == CHAT_CONV_PARTIAL_UNIQUE_INDEX and tbl == "chat_conversations":
            _ensure_chat_conv_partial_unique(raw_cursor, tbl, idx)
        else:
            log.warning(
                "mysql_compat: skip partial unique index %s on %s "
                "(MySQL has no partial index; refusing to widen to full-column "
                "unique). WHERE %s", idx, tbl, where)
        return True
    raw_cursor.execute(
        "SELECT COUNT(*) FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s",
        (tbl, idx),
    )
    row = raw_cursor.fetchone()
    exists = bool(row) and row[0] > 0
    _drain = getattr(raw_cursor, "fetchall", None)
    if _drain is not None:
        _drain()
    if not exists:
        col_list = [c.strip().strip("`\"") for c in cols.split(",")]
        fixed_cols = []
        for col in col_list:
            _paren = col.find("(")
            if _paren > 0:
                col = col[:_paren].strip()
            raw_cursor.execute(
                "SELECT DATA_TYPE FROM information_schema.columns "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
                (tbl, col),
            )
            row = raw_cursor.fetchone()
            if row and row[0] and row[0].lower() in ("text", "tinytext", "mediumtext", "longtext", "blob", "mediumblob", "longblob"):
                fixed_cols.append(f"`{col}`(191)")
            else:
                fixed_cols.append(f"`{col}`")
        try:
            raw_cursor.execute(f"CREATE {unique}INDEX `{idx}` ON `{tbl}` ({', '.join(fixed_cols)})")
        except Exception as e:
            if "1061" in str(e) or "already exists" in str(e).lower():
                return True
            raise
    return True


def run_virtual_sql(raw_cursor, sql: str, params=None) -> bool:
    if execute_create_index_if_not_exists(raw_cursor, sql):
        return True
    m = _PRAGMA_TABLE_INFO_RE.match(sql)
    if m:
        _scope, _scope_args = _schema_scope(m.group(2))
        raw_cursor.execute(
            "SELECT ORDINAL_POSITION-1, COLUMN_NAME, COLUMN_TYPE, "
            "IF(IS_NULLABLE='NO',1,0), COLUMN_DEFAULT, IF(COLUMN_KEY='PRI',1,0) "
            "FROM information_schema.columns WHERE " + _scope +
            " AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
            _scope_args + (m.group(2).strip("`\"'").split(".")[-1],),
        )
        return True
    m = _PRAGMA_INDEX_LIST_RE.match(sql)
    if m:
        _iscope, _iargs = _schema_scope(m.group(1))
        raw_cursor.execute(
            "SELECT 0, INDEX_NAME, IF(NON_UNIQUE=0,1,0) "
            "FROM information_schema.statistics WHERE " + _iscope +
            " AND TABLE_NAME=%s GROUP BY INDEX_NAME, NON_UNIQUE",
            _iargs + (m.group(1).strip("`\"'").split(".")[-1],),
        )
        return True
    m = _PRAGMA_INDEX_INFO_RE.match(sql)
    if m:
        raw_cursor.execute(
            "SELECT SEQ_IN_INDEX-1, 0, COLUMN_NAME FROM information_schema.statistics "
            "WHERE TABLE_SCHEMA=DATABASE() AND INDEX_NAME=%s ORDER BY SEQ_IN_INDEX",
            (m.group(1).strip("`\"'"),),
        )
        return True
    if _SQLITE_MASTER_NAME_RE.match(sql):
        raw_cursor.execute("SHOW TABLES")
        return True
    if _SQLITE_MASTER_NAME_PARAM_RE.match(sql) and params:
        tbl = params[0] if isinstance(params, (tuple, list)) else params
        raw_cursor.execute(
            "SELECT TABLE_NAME FROM information_schema.tables "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
            (tbl,),
        )
        return True
    return False


def _translate_create_table(sql: str) -> str:
    m = re.match(r"^\s*(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\w]+(?:\.[`\"\w]+)?\s*\()",
                 sql, re.I)
    if not m:
        return sql
    head = m.group(1)
    body = sql[m.end():]
    trailing = ""
    stripped = body.rstrip()
    if stripped.endswith(";"):
        trailing = ";"
        stripped = stripped[:-1].rstrip()
    if stripped.endswith(")"):
        stripped = stripped[:-1]
    else:
        return sql
    body = stripped
    cols = _split_create_columns(body)

    index_cols = set()
    for c in cols:
        cm = re.match(r"(?:CONSTRAINT\s+\w+\s+)?(?:PRIMARY\s+KEY|UNIQUE)\s*\((.*)\)\s*$", c, re.I)
        if cm:
            for name in re.findall(r"[`\"\w]+", cm.group(1)):
                if name not in ("PRIMARY", "KEY", "UNIQUE"):
                    index_cols.add(name.strip("`\""))

    out = []
    for c in cols:
        is_constraint = bool(re.match(r"^(?:CONSTRAINT\s+\w+\s+)?(?:PRIMARY\s+KEY|UNIQUE)\s*\(", c, re.I))
        if is_constraint:
            out.append(c)
            continue
        name_m = re.match(r"^([`\"\w]+)", c)
        col_name = name_m.group(1).strip("`\"") if name_m else ""
        if col_name in index_cols:
            c = re.sub(r"^([`\"\w]+\s+)TEXT\b", r"\1VARCHAR(191)", c, count=1, flags=re.I)
        if re.search(r"\bTEXT\b[^,]*\bUNIQUE\b", c, re.I) and not re.search(r"\bUNIQUE\s*\(", c, re.I):
            c = re.sub(r"\bTEXT\b", "VARCHAR(191)", c, count=1, flags=re.I)
        c = _COL_TEXT_PK_RE.sub(
            lambda mm: f"{mm.group(1)}{mm.group(2)} VARCHAR(191){mm.group(3) or ''} PRIMARY KEY",
            c,
        )
        c = _COL_INT_PK_AUTOINC_RE.sub(
            lambda mm: f"{mm.group(1)}{mm.group(2)} INT AUTO_INCREMENT PRIMARY KEY", c
        )
        if _COL_TEXT_DEFAULT_RE.search(c) or _COL_TEXT_DEFAULT2_RE.search(c):
            if re.match(r"^[`\"\w]+\s+(?:MEDIUMTEXT|LONGTEXT|TEXT)\b", c, re.I) and "PRIMARY KEY" not in c.upper():
                type_m = re.match(r"^[`\"\w]+\s+(MEDIUMTEXT|LONGTEXT|TEXT)\b", c, re.I)
                col_type = type_m.group(1).upper() if type_m else "TEXT"
                name_m = re.match(r"^(\s*)([`\"\w]+)", c)
                not_null = " NOT NULL" if re.search(r"\bNOT\s+NULL\b", c, re.I) else ""
                c = f"{name_m.group(1)}{name_m.group(2)} {col_type}{not_null}"
        if _COL_TEXT_DEFAULT_NUM_RE.search(c) and "PRIMARY KEY" not in c.upper():
            _m = _COL_TEXT_DEFAULT_NUM_RE.search(c)
            c = f"{_m.group(1)}{_m.group(2)} {_m.group(3).split('DEFAULT')[0].rstrip()}"
        c = _COL_DATETIME_DEFAULT_RE.sub("CAST(NOW() AS CHAR)", c)
        out.append(c)
    body = head + ", ".join(out) + ")"
    # 建表显式钉住 utf8mb4：SQLite 的 TEXT 恒为 UTF-8，MySQL 却按**库默认字符集**建列。
    # 连接是 utf8mb4、表是 latin1 时，服端把 CJK 转码为 0x3F 再落库（#7518：反馈 title/body
    # 整段中文变 '?'，非文本列不受影响）——不能把 UTF-8 的正确性押在运维建库参数上。
    if not re.search(r"\b(?:CHARSET|CHARACTER\s+SET)\s*=", sql, re.I):
        body += " ENGINE=InnoDB CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
    return body + trailing


_CONFLICT_UPSERT_RE = re.compile(
    r"(?is)\bON\s+CONFLICT\s*\(([^)]+)\)\s+DO\s+UPDATE\s+SET\s+"
    r"(.+?)(?=(?:\bON\s+CONFLICT\b)|$)")

def _mysql_upsert_repl(m):
    _sets = m.group(2)
    _sets = re.sub(r"excluded\.`([^`]*)`", r"VALUES(`\1`)", _sets)
    _sets = re.sub(r"excluded\.([A-Za-z0-9_]+)", r"VALUES(\1)", _sets)
    return "ON DUPLICATE KEY UPDATE " + _sets


def translate_sql(sql: str) -> str:
    if not sql or not sql.strip():
        return sql
    if _PRAGMA_TABLE_INFO_RE.match(sql):
        return sql
    if _PRAGMA_INDEX_LIST_RE.match(sql) or _PRAGMA_INDEX_INFO_RE.match(sql):
        return sql
    if _PRAGMA_IGNORE_RE.match(sql):
        return "__NOOP__"
    if _SQLITE_MASTER_NAME_RE.match(sql):
        return "SHOW TABLES"
    if _SQLITE_MASTER_NAME_PARAM_RE.match(sql):
        return sql
    if _SQLITE_MASTER_SQL_RE.match(sql):
        return sql
    if _CREATE_INDEX_RE.match(sql):
        return sql

    if re.match(r"^\s*CREATE\s+TABLE\b", sql, re.I):
        sql = _translate_create_table(sql)

    sql = re.sub(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", "REPLACE INTO", sql, flags=re.I)
    sql = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT IGNORE INTO", sql, flags=re.I)
    sql = _CONFLICT_UPSERT_RE.sub(_mysql_upsert_repl, sql)
    sql = _COL_DATETIME_DEFAULT_RE.sub("CAST(NOW() AS CHAR)", sql)
    sql = _CONCAT_RE.sub(r"CONCAT('gitcode:', \1)", sql)
    sql = _LIT_CONCAT_RE.sub(r"CONCAT('\1', \2)", sql)
    sql = re.sub(r"\bCAST\((.+?)\s+AS\s+TEXT\)", r"CAST(\1 AS CHAR)", sql, flags=re.I)
    sql = re.sub(r"\bCAST\((.+?)\s+AS\s+INTEGER\)", r"CAST(\1 AS SIGNED)", sql, flags=re.I)
    sql = _replace_qmarks(sql)
    if re.search(r"\bmeta\b", sql, re.I):
        sql = _backtick_key(sql)
    if re.match(r"^\s*(CREATE\s+TABLE|ALTER\s+TABLE)", sql, re.I):
        sql = re.sub(r"(?<![`\w])binary(?![`\w])", "`binary`", sql, flags=re.I)
    if re.match(r"^\s*ALTER\s+TABLE", sql, re.I):
        def _alter_text_default(mm):
            return f"{mm.group(1)}{_text_default_clause(mm.group(2), None)}"

        sql = re.sub(
            r"(\bADD\s+COLUMN\s+[`\"\w]+\s+TEXT(?:\s+NOT\s+NULL)?\s+DEFAULT\s+)'((?:[^'\\]|\\.)*)'",
            lambda mm: f"{mm.group(1)}('{mm.group(2)}')", sql, flags=re.I)
        sql = re.sub(
            r"(\bMODIFY\s+(?:COLUMN\s+)?[`\w]+\s+(?:TEXT|MEDIUMTEXT|LONGTEXT)(?:\s+NOT\s+NULL)?\s+DEFAULT\s+)'((?:[^'\\]|\\.)*)'",
            lambda mm: f"{mm.group(1)}('{mm.group(2)}')", sql, flags=re.I)
    m = re.match(r"^\s*DELETE\s+FROM\s+([`\"\w]+)\b([\s\S]*)$", sql, re.I)
    if m:
        tbl = m.group(1).strip("`\"")
        rest = m.group(2)
        notin = re.search(r"NOT\s+IN\s*\(", rest, re.I)
        if notin:
            start = notin.end() - 1
            depth = 0
            i = start
            while i < len(rest):
                if rest[i] == "(":
                    depth += 1
                elif rest[i] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            inner = rest[start + 1:i]
            if re.search(r"\bFROM\s+[`\"\w]*\b" + re.escape(tbl) + r"\b", inner, re.I):
                wrapped = "(SELECT * FROM (" + inner + ") AS __derived)"
                rest = rest[:start] + wrapped + rest[i + 1:]
                sql = "DELETE FROM `" + tbl + "`" + rest
    return sql


_NATIVE_PLACEHOLDER_RE = re.compile(r"%(?:\([^)]+\))?s")


def _replace_qmarks(sql: str) -> str:
    out, in_str, i = [], None, 0
    while i < len(sql):
        ch = sql[i]
        if in_str:
            out.append("%%" if ch == "%" else ch)
            if ch == in_str and sql[i - 1:i] != "\\":
                in_str = None
        elif ch in "'\"":
            in_str = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%":
            m = _NATIVE_PLACEHOLDER_RE.match(sql, i)
            if m:
                out.append(m.group(0))
                i += len(m.group(0))
                continue
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _backtick_key(sql: str) -> str:
    placeholders = []
    def _protect(mm):
        placeholders.append(mm.group(0))
        return f"__KWP{len(placeholders) - 1}__"
    pat = re.compile(r"\b(?:(?:PRIMARY|UNIQUE|FOREIGN|INDEX)\s+KEY|ON\s+DUPLICATE\s+KEY)\b", re.I)
    sql2 = pat.sub(_protect, sql)
    out, in_str, i = [], None, 0
    while i < len(sql2):
        ch = sql2[i]
        if in_str:
            out.append(ch)
            if ch == in_str and sql2[i - 1:i] != "\\":
                in_str = None
        elif ch in "'\"":
            in_str = ch
            out.append(ch)
        else:
            if (ch.lower() == "k" and re.match(r"key(?![A-Za-z0-9_])", sql2[i:], re.I)
                    and (i == 0 or not re.match(r"[A-Za-z0-9_]", sql2[i - 1]))
                    and (i == 0 or sql2[i - 1] != "`")):
                out.append("`key`")
                i += 3
                continue
            out.append(ch)
        i += 1
    result = "".join(out)
    for idx, kw in enumerate(placeholders):
        result = result.replace(f"__KWP{idx}__", kw)
    return result




class MySQLCompatCursor:

    def __init__(self, conn: "MySQLCompatDB"):
        self._conn = conn
        self._rows = None
        self._idx = 0
        self._pycur = None
        self.rowcount = -1
        self.lastrowid = None
        self.description = None

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def execute(self, sql: str, params=None):
        try:
            from src.kernel.db import qualify_sql
            sql = qualify_sql(sql)
        except Exception as e:
            log.warning(f"mysql_compat: qualify_sql failed, falling back to raw SQL: {sql[:80]!r} ({e})")
        if params is not None and not isinstance(params, (tuple, list, dict)):
            params = (params,)
        m = _PRAGMA_TABLE_INFO_RE.match(sql)
        if m:
            scr_scope, scr_args = _schema_scope(m.group(2))
            tbl = m.group(2).strip("`\"'").split(".")[-1]
            q = (
                "SELECT ORDINAL_POSITION-1, COLUMN_NAME, COLUMN_TYPE, "
                "IF(IS_NULLABLE='NO',1,0), COLUMN_DEFAULT, IF(COLUMN_KEY='PRI',1,0) "
                "FROM information_schema.columns WHERE " + scr_scope +
                " AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION"
            )
            cur = self._conn._raw_cursor()
            cur.execute(q, scr_args + (tbl,))
            self._rows = list(cur.fetchall())
            self._idx = 0
            self.description = [("cid",), ("name",), ("type",), ("notnull",), ("dflt_value",), ("pk",)]
            self.rowcount = len(self._rows)
            self._pycur = None
            return self
        m = _PRAGMA_INDEX_LIST_RE.match(sql)
        if m:
            ild_scope, ild_args = _schema_scope(m.group(1))
            tbl = m.group(1).strip("`\"'").split(".")[-1]
            q = (
                "SELECT 0, INDEX_NAME, IF(NON_UNIQUE=0,1,0) "
                "FROM information_schema.statistics WHERE " + ild_scope +
                " AND TABLE_NAME=%s GROUP BY INDEX_NAME, NON_UNIQUE"
            )
            cur = self._conn._raw_cursor()
            cur.execute(q, ild_args + (tbl,))
            self._rows = list(cur.fetchall())
            self._idx = 0
            self.description = [("seq",), ("name",), ("unique",)]
            self.rowcount = len(self._rows)
            self._pycur = None
            return self
        m = _PRAGMA_INDEX_INFO_RE.match(sql)
        if m:
            idx = m.group(1).strip("`\"'")
            q = (
                "SELECT SEQ_IN_INDEX-1, 0, COLUMN_NAME FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA=DATABASE() AND INDEX_NAME=%s ORDER BY SEQ_IN_INDEX"
            )
            cur = self._conn._raw_cursor()
            cur.execute(q, (idx,))
            self._rows = list(cur.fetchall())
            self._idx = 0
            self.description = [("seqno",), ("cid",), ("name",)]
            self.rowcount = len(self._rows)
            self._pycur = None
            return self
        if _SQLITE_MASTER_NAME_PARAM_RE.match(sql) and params:
            tbl = params[0] if isinstance(params, (tuple, list)) else params
            cur = self._conn._raw_cursor()
            cur.execute(
                "SELECT TABLE_NAME FROM information_schema.tables "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
                (tbl,))
            row = cur.fetchone()
            self._rows = [(tbl,)] if row and row[0] == tbl else []
            self._idx = 0
            self.description = [("name",)]
            self.rowcount = len(self._rows)
            self._pycur = None
            return self
        m = _SQLITE_MASTER_SQL_RE.match(sql)
        if m:
            tbl = m.group(1)
            cur = self._conn._raw_cursor()
            try:
                cur.execute(f"SHOW CREATE TABLE `{tbl}`")
                row = cur.fetchone()
                if row and row[1]:
                    create_sql = re.sub(r"`([^`]+)`", r"\1", row[1])
                    create_sql = re.sub(r",(?=[^\s])", ", ", create_sql)
                    self._rows = [(create_sql,)]
                else:
                    self._rows = []
            except Exception:
                self._rows = []
            self._idx = 0
            self.description = [("sql",)]
            self.rowcount = len(self._rows)
            self._pycur = None
            return self
        if _CREATE_INDEX_RE.match(sql) and execute_create_index_if_not_exists(
                self._conn._raw_cursor(), sql):
            self._rows = []
            self.rowcount = 0
            self._pycur = None
            return self
        if sql == "__NOOP__":
            self._rows = []
            self.rowcount = 0
            self._pycur = None
            return self

        t = translate_sql(sql)
        cur = self._conn._raw_cursor()
        _otel_span = None
        try:
            from src.kernel.otel import start_db_span
            _dbn = ""
            try:
                _dbn = (getattr(self._conn, "_cfg", None) or {}).get("database", "")
            except Exception:
                _dbn = ""
            _otel_span = start_db_span(t, db_name=_dbn)
        except Exception:
            _otel_span = None
        try:
            cur.execute(t, params)
        except Exception as _otel_exc:
            if _otel_span is not None:
                try:
                    from src.kernel.otel import end_db_span
                    end_db_span(_otel_span, rowcount=None, exc=_otel_exc)
                except Exception:
                    pass
                _otel_span = None
            raise
        else:
            if _otel_span is not None:
                try:
                    from src.kernel.otel import end_db_span
                    end_db_span(_otel_span, rowcount=getattr(cur, "rowcount", None))
                except Exception:
                    _otel_span = None
        if _is_read_only_statement(t):
            self._conn.commit()
        self._pycur = cur
        self.rowcount = cur.rowcount
        self.lastrowid = cur.lastrowid
        self.description = cur.description
        self._rows = None
        self._idx = 0
        if not _is_read_only_statement(t):
            try:
                self._conn._bump_total_changes(max(int(getattr(cur, "rowcount", 0) or 0), 1))
            except Exception:
                pass
            try:
                if _is_issue_status_write(t):
                    self._conn._bump_issue_status_write()
            except Exception:
                pass
        return self

    def executemany(self, sql: str, seq_of_params):
        rows = list(seq_of_params)
        if not rows:
            return self
        min_rows = int(os.environ.get("MYSQL_COMPAT_MULTIROW_MIN_ROWS", "8") or 8)
        stripped_sql = sql.strip()
        values_match = _INSERT_VALUES_RE.match(stripped_sql)
        if values_match and len(rows) >= min_rows and _is_placeholder_row(values_match.group(2)):
            tuple_width = None
            valid = True
            for params in rows:
                if isinstance(params, dict):
                    valid = False
                    break
                if not isinstance(params, (tuple, list)):
                    params = (params,)
                if tuple_width is None:
                    tuple_width = len(params)
                elif len(params) != tuple_width:
                    valid = False
                    break
            if valid and tuple_width:
                prefix = stripped_sql[:values_match.start(2)]
                suffix = stripped_sql[values_match.end(2):]
                row_sql = "(" + ",".join("?" for _ in range(tuple_width)) + ")"
                max_params = int(os.environ.get("MYSQL_COMPAT_MAX_PARAMS", "1000") or 1000)
                batch_rows = max(1, max_params // tuple_width)
                for i in range(0, len(rows), batch_rows):
                    chunk = rows[i:i + batch_rows]
                    placeholders = ",".join(row_sql for _ in chunk)
                    params: list = []
                    for row in chunk:
                        if not isinstance(row, (tuple, list)):
                            row = (row,)
                        params.extend(row)
                    self.execute(prefix + placeholders + suffix, tuple(params))
                return self
        for params in rows:
            self.execute(sql, params)
        return self

    def fetchone(self):
        if self._pycur is not None:
            row = self._pycur.fetchone()
            return row
        if self._rows is None:
            return None
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self):
        if self._pycur is not None:
            rows = self._pycur.fetchall()
            return list(rows) if rows is not None else []
        if self._rows is None:
            return []
        rows = self._rows[self._idx:]
        self._idx = len(self._rows)
        return list(rows)

    def fetchmany(self, size: int = 1):
        if self._pycur is not None:
            rows = self._pycur.fetchmany(size)
            return list(rows) if rows is not None else []
        if self._rows is None:
            return []
        rows = self._rows[self._idx:self._idx + size]
        self._idx += len(rows)
        return list(rows)

    def close(self):
        self._rows = None
        if self._pycur is not None:
            try:
                self._pycur.close()
            except Exception:
                pass
        self._pycur = None


class MySQLCompatDB:

    def __init__(self, **kwargs):
        self._cfg = kwargs
        self._local = threading.local()
        self._lock = threading.RLock()
        self._pool = None
        self._total_changes = 0
        self._issue_status_write_gen = 0
        self._pool_disabled = os.environ.get("DB_POOL_DISABLED", "").lower() in ("1", "true", "yes")
        _DB_INSTANCES.add(self)

    def _bump_total_changes(self, n: int):
        with self._lock:
            self._total_changes += max(int(n or 0), 0)

    def _bump_issue_status_write(self):
        with self._lock:
            self._issue_status_write_gen += 1

    @property
    def issue_status_write_generation(self) -> int:
        with self._lock:
            return self._issue_status_write_gen

    @property
    def total_changes(self) -> int:
        with self._lock:
            return self._total_changes

    def _ensure_pool(self):
        if self._pool is not None or self._pool_disabled:
            return
        try:
            from dbutils.pooled_db import PooledDB
        except ImportError:
            log.warning("DBUtils not installed, falling back to per-thread connection (DB_POOL_DISABLED=1)")
            self._pool_disabled = True
            return
        try:
            self._pool = PooledDB(
                creator=_pymysql_connect,
                mincached=int(os.environ.get("DB_POOL_MIN", "2")),
                maxcached=int(os.environ.get("DB_POOL_MAX_CACHED", "16")),
                maxconnections=int(os.environ.get("DB_POOL_MAX_CONNECTIONS", "32")),
                blocking=False,
                host=self._cfg.get("host", "127.0.0.1"),
                port=self._cfg.get("port", 3306),
                user=self._cfg.get("user", ""),
                password=self._cfg.get("password", ""),
                database=self._cfg.get("database", ""),
                charset=self._cfg.get("charset", "utf8mb4"),
                autocommit=False,
                connect_timeout=10,
                read_timeout=_DB_READ_TIMEOUT,
                write_timeout=_DB_WRITE_TIMEOUT,
                ping=1,
                init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
            )
            log.info("MySQLCompatDB: connection pool initialized "
                     f"(min={os.environ.get('DB_POOL_MIN', '2')}, "
                     f"max_cached={os.environ.get('DB_POOL_MAX_CACHED', '16')}, "
                     f"max_conn={os.environ.get('DB_POOL_MAX_CONNECTIONS', '32')})")
        except Exception as e:
            log.warning(f"MySQLCompatDB: pool init failed ({e}), falling back to per-thread connection")
            self._pool_disabled = True

    def _conn_alive(self, conn) -> bool:
        last = float(getattr(self._local, "conn_alive_at", 0.0) or 0.0)
        if time.time() - last < _DB_PING_IDLE_SECONDS:
            return True
        sock = getattr(conn, "_sock", None)
        prev = None
        try:
            if sock is not None:
                prev = sock.gettimeout()
                sock.settimeout(_DB_PING_TIMEOUT_SECONDS)
            conn.ping(reconnect=True)
            self._local.conn_alive_at = time.time()
            return True
        except Exception as e:
            log.warning(f"MySQLCompatDB: 池化连接失活，丢弃重建: {e}")
            return False
        finally:
            if sock is not None and prev is not None:
                try:
                    sock.settimeout(prev)
                except Exception as e:
                    log.debug(f"mysql_compat: restore socket timeout failed: {e}")

    def _drop_local_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        self._local.conn_alive_at = 0.0
        if conn is not None:
            try:
                conn.close()
            except Exception as e:
                log.debug(f"mysql_compat: close dead pooled conn failed: {e}")

    def _borrow_pooled_conn(self):
        deadline = time.monotonic() + _DB_POOL_WAIT_TIMEOUT
        started = time.monotonic()
        warned = False
        pool = self._pool
        if pool is None:
            raise RuntimeError("connection pool not initialized")
        while True:
            try:
                return pool.connection()
            except Exception as e:
                if type(e).__name__ not in ("TooManyConnectionsError", "TooManyConnections"):
                    raise
                waited = time.monotonic() - started
                if waited >= _DB_POOL_WAIT_TIMEOUT:
                    st = self.pool_stats()
                    log.error(
                        f"MySQLCompatDB[{self._cfg.get('database', '')}]: 借连接超时 "
                        f"{_DB_POOL_WAIT_TIMEOUT:.0f}s（池已满 in_use={st.get('in_use')}/"
                        f"{st.get('max')}），本次请求快速失败以免拖死整个进程")
                    raise TimeoutError(
                        f"db pool exhausted ({st.get('in_use')}/{st.get('max')}) "
                        f"after {_DB_POOL_WAIT_TIMEOUT:.0f}s")
                if not warned and waited >= _DB_POOL_WARN_WAIT:
                    warned = True
                    st = self.pool_stats()
                    log.warning(
                        f"MySQLCompatDB[{self._cfg.get('database', '')}]: 等待池连接 "
                        f"{waited:.1f}s（in_use={st.get('in_use')}/{st.get('max')}）")
                time.sleep(0.05)

    def pool_stats(self) -> dict:
        p = self._pool
        base = {"database": self._cfg.get("database", ""), "enabled": p is not None}
        if p is None:
            base.update({"max": 0, "in_use": 0, "idle": 0})
            return base
        try:
            idle = len(getattr(p, "_idle_cache", []) or [])
            total = int(getattr(p, "_connections", 0) or 0)
            mx = int(getattr(p, "_maxconnections", 0) or 0)
            base.update({"max": mx, "in_use": max(total - idle, 0), "idle": idle})
        except Exception:
            base.update({"max": 0, "in_use": 0, "idle": 0})
        return base

    def release_thread_connection(self) -> bool:
        if self._pool is None:
            return False
        if getattr(self._local, "conn", None) is None:
            return False
        self._drop_local_conn()
        return True

    def _raw_cursor(self):
        if self._pool is None:
            self._ensure_pool()

        if self._pool is not None:
            conn = getattr(self._local, "conn", None)
            if conn is not None and not self._conn_alive(conn):
                self._drop_local_conn()
                conn = None
            if conn is None:
                conn = self._borrow_pooled_conn()
                self._local.conn = conn
                self._local.conn_alive_at = time.time()
            return conn.cursor()

        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = _pymysql_connect(
                host=self._cfg.get("host", "127.0.0.1"),
                port=self._cfg.get("port", 3306),
                user=self._cfg.get("user", ""),
                password=self._cfg.get("password", ""),
                database=self._cfg.get("database", ""),
                charset=self._cfg.get("charset", "utf8mb4"),
                autocommit=False,
                connect_timeout=10,
                read_timeout=_DB_READ_TIMEOUT,
                write_timeout=_DB_WRITE_TIMEOUT,
            )
            self._local.conn = conn
        try:
            conn.ping(reconnect=True)
        except Exception:
            conn = _pymysql_connect(
                host=self._cfg.get("host", "127.0.0.1"),
                port=self._cfg.get("port", 3306),
                user=self._cfg.get("user", ""),
                password=self._cfg.get("password", ""),
                database=self._cfg.get("database", ""),
                charset=self._cfg.get("charset", "utf8mb4"),
                autocommit=False,
                connect_timeout=10,
                read_timeout=_DB_READ_TIMEOUT,
                write_timeout=_DB_WRITE_TIMEOUT,
            )
            self._local.conn = conn
        return conn.cursor()

    def cursor(self):
        return MySQLCompatCursor(self)

    def execute(self, sql: str, params=None):
        cur = MySQLCompatCursor(self)
        cur.execute(sql, params)
        return cur

    def executemany(self, sql: str, seq_of_params):
        cur = MySQLCompatCursor(self)
        cur.executemany(sql, seq_of_params)
        return cur

    def commit(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.commit()
            if self._pool is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                self._local.conn = None

    def rollback(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.rollback()
            if self._pool is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                self._local.conn = None

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def executescript(self, sql: str):
        for stmt in re.split(r";\s*(?:\n|$)", sql):
            stmt = stmt.strip()
            if stmt:
                self.execute(stmt)

    def dedicated_connection(self):
        return DedicatedConnection(_require_pymysql().connect(**_dedicated_connect_params(self._cfg)))


def _dedicated_connect_params(cfg: dict) -> dict:
    return {
        "host": cfg.get("host", "127.0.0.1"),
        "port": cfg.get("port", 3306),
        "user": cfg.get("user", ""),
        "password": cfg.get("password", ""),
        "database": cfg.get("database", ""),
        "charset": cfg.get("charset", "utf8mb4"),
        "autocommit": False,
        "connect_timeout": 10,
        "read_timeout": _DB_READ_TIMEOUT,
        "write_timeout": _DB_WRITE_TIMEOUT,
    }


class DedicatedConnection:

    def __init__(self, conn):
        self._conn = conn
        self.closed = False

    def cursor(self):
        if self.closed:
            raise RuntimeError("DedicatedConnection is closed")
        return self._conn.cursor()

    def commit(self):
        if self.closed:
            raise RuntimeError("DedicatedConnection is closed")
        self._conn.commit()

    def rollback(self):
        if self.closed:
            raise RuntimeError("DedicatedConnection is closed")
        self._conn.rollback()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
