"""chat 路由必须走 runtime/public 的具名查询，不得自己碰数据库。

原来这条门禁叫 `test_no_direct_cross_domain_sql_in_chat_routes`，用 7 条字面正则
去匹配 chat.py 里的 SQL。两个毛病：

  1. 名字说「跨域」，但 chat_messages / chat_conversations / issue / events 全部
     归 runtime，chat.py 本身也在 runtime —— 这实际是**域内分层**规则（路由层 →
     具名查询 → 表），不是跨域。真正的跨域检查在 test_foreign_table_refs.py。
  2. 黑名单只认写死的那 7 种写法，所以它绿着的时候，chat.py 里还留着两条直查：

         UPDATE issue SET conversation_id=? WHERE repo_key=? AND issue_number=?
         SELECT repo_key, event_type, title, payload FROM events WHERE seq=?

     两条都漏，因为 `FROM chat_messages WHERE task_id` 匹配不到
     `FROM events WHERE seq`，而 `FROM issue` 根本不在名单里。

现在改成结构性判定：既然规则是「路由层不碰 DB」，就直接断言这个文件里没有任何
SQL 语句、没有游标操作。比列举写法更强，也不会随新写法失效。
"""

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[2]
CHAT = REPO / "src" / "domains" / "runtime" / "routes" / "chat.py"
RT_PUBLIC = REPO / "src" / "domains" / "runtime" / "public" / "__init__.py"

SQL_STATEMENT = re.compile(
    r"\b(SELECT|INSERT\s+INTO|REPLACE\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|"
    r"CREATE\s+TABLE|ALTER\s+TABLE|DROP\s+TABLE)\b", re.I)

# 游标入口。chat.py 一旦出现这些，说明又开始自己发 SQL 了。
CURSOR_HANDLES = (".execute(", ".executemany(", "cursor(", ".fetchone(", ".fetchall(")


def _chat_src() -> str:
    return CHAT.read_text(encoding="utf-8")


def _strip_comments(src: str) -> str:
    out = []
    for line in src.splitlines():
        i = line.find("#")
        out.append(line if i < 0 else line[:i])
    return "\n".join(out)


def test_chat_routes_use_named_queries_not_raw_sql():
    src = _strip_comments(_chat_src())
    hits = [f"{m.group(0)} @ chat.py:{src[:m.start()].count(chr(10)) + 1}"
            for m in SQL_STATEMENT.finditer(src)]
    assert not hits, (
        "chat.py 里出现了 SQL 语句，路由层应当只调 runtime/public 的具名查询：\n  "
        + "\n  ".join(hits[:10])
        + "\n→ 读用 read_one_any/read_all_any，写用 exec_any；SQL 加到 runtime/public "
          "的 _ANY_QUERIES（跨库语法差异另配 _ANY_QUERIES_MYSQL）。")

    handles = [tok for tok in CURSOR_HANDLES if tok in src]
    assert not handles, (
        "chat.py 里出现了游标操作 %s：即使不写完整 SQL，拿游标就等于绕开具名查询层。"
        % handles)


def test_named_queries_registered_in_runtime_public():
    src = RT_PUBLIC.read_text(encoding="utf-8")
    for name in ("messages_by_task", "conversation_delete_by_im",
                 "repo_im_delete_by_app", "bot_seen_delete_by_app",
                 "chat_local_engines", "chat_user_engines",
                 "chat_skills_all", "chat_skill_scope_by_id",
                 "chat_engine_by_id", "chat_skill_id_scope",
                 "chat_skill_id_scope_owner",
                 # 原先写在 chat.py 里直查/直写的两条，已上收到具名查询
                 "event_by_seq", "issue_set_conversation"):
        # runtime/public 里两个字典的引号风格不统一（_READ_QUERIES 用双引号，
        # _ANY_QUERIES 后段用单引号），这里两种都认，别让引号风格决定门禁红绿。
        assert f"'{name}'" in src or f'"{name}"' in src, (
            f"runtime public 缺少具名查询 {name}")


def test_messages_by_task_column_order_is_fixed():
    src = RT_PUBLIC.read_text(encoding="utf-8")
    m = re.search(r"'messages_by_task':\s*\((.*?)\),", src, flags=re.S)
    assert m, "未找到 messages_by_task 定义"
    block = " ".join(m.group(1).split())
    assert "SELECT id, role, generate_status, content, conversation_id" in block
    assert "WHERE task_id=? ORDER BY id" in block


def test_engine_and_skill_pickers_use_named_queries():
    src = _chat_src()
    assert "query_engines_status(" in src, "chat.py 未使用 runtime public 的 query_engines_status"
    assert "derive_runtime_health" in src or "derive_local_runtime_health" in src, \
        "chat.py 未使用 runtime public 的健康派生"
    for name in ("chat_skills_all", "chat_skill_scope_by_id",
                 "chat_engine_by_id", "chat_skill_id_scope",
                 "chat_skill_id_scope_owner"):
        assert f'"{name}"' in src, f"chat.py 未使用具名查询 {name}"


def test_status_and_stream_use_the_named_query():
    src = _chat_src()
    assert src.count('read_all_any("messages_by_task"') >= 2, \
        "status 与 stream 的 DB 兜底都应走 messages_by_task"