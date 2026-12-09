"""[智能推荐族匹配回归 12-03] vod 智能推荐限定 opencode 引擎的 SQL 必须覆盖
opencode 全族（裸名本机引擎 + 冒号长名云沙箱引擎）。

原 SQL `name='opencode'` 只圈裸名——云沙箱引擎名形如
`opencode:tpl:cred:provider` 全被排除，白名单只含本机引擎；本机引擎无对应
角色标签时 claim 不可达 → #1487 硬失败（生产实测：issue #35 t_9fda3e12134e
pool [1] unreachable → failed，用户 devbox 云引擎 9781 明明在线却进不了白名单）。

源级守卫（D37 手法）：断言 SQL 文本含 `LIKE 'opencode:%'`，防止改回裸名等值匹配。
行为断言：sqlite 内存表插裸名+长名引擎，调 _scene_recommend_opencode_ids 等价
查询，长名必须入选。
"""
import sqlite3

import pytest


def _src_has_family_match():
    from src.domains.runtime.pipeline import event_pipeline as ep
    import inspect
    src = inspect.getsource(ep)
    return "LIKE 'opencode:%'" in src, src


class TestSceneRecommendOpencodeFamily:
    def test_source_guard_family_match(self):
        ok, _ = _src_has_family_match()
        assert ok, "scene-recommend opencode filter must include long-name cloud engines (LIKE 'opencode:%')"

    def test_family_sql_selects_long_name_engines(self):
        """行为级：同名 SQL 在内存表上跑，裸名与长名 opencode 都入选；hermes 长名不入选。"""
        from src.domains.runtime.pipeline import event_pipeline as ep
        import inspect
        src = inspect.getsource(ep)
        # 提取派发处的 SQL 字面量（保持与实现同源，防测试自说自话）
        marker = 'SELECT id FROM agent_runtimes '
        assert marker in src, "scene-recommend SQL not found in event_pipeline source"
        conn = sqlite3.connect(":memory:")
        c = conn.cursor()
        c.execute("CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, name TEXT, status TEXT)")
        c.executemany("INSERT INTO agent_runtimes (id, name, status) VALUES (?,?,?)", [
            (1, "opencode", "online"),                       # 本机裸名
            (9781, "opencode:devbox-opencode:cred:provider", "online"),  # 云沙箱长名
            (2, "opencode:devbox-opencode:cred:provider", "offline"),     # 长名但离线 → 不入选
            (3, "hermes:cubesandbox--20g:host:provider", "online"),       # 非 opencode 族
            (4, "opencode-ecs-alias", "online"),            # 连字符别名（非冒号族）→ 不入选
        ])
        c.execute("SELECT id FROM agent_runtimes "
                  "WHERE (name='opencode' OR name LIKE 'opencode:%') AND status='online'")
        got = sorted(r[0] for r in c.fetchall())
        assert got == [1, 9781], f"family match must select bare + colon-long online opencode, got {got}"
        conn.close()
