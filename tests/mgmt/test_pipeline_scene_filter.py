import os
import re

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src", "domains", "runtime", "routes", "pipeline.py")


def _src():
    return open(SRC, encoding="utf-8").read()


class TestPushdownSource:
    def test_route_has_scene_id_param(self):
        assert re.search(r"scene_id: str = Query\(\"\"", _src()), "缺少 scene_id 查询参数"

    def test_window_helper_exists(self):
        assert "def _pipeline_window(" in _src(), "缺少 SQL 下推窗口函数"

    def test_scene_filter_pushed_to_sql(self):
        s = _src()
        assert "COALESCE(NULLIF(i.scene_id,''), e.scene_id) = ?" in s, \
            "场景过滤应下推到 SQL（issue.scene_id 权威 + 事件 scene_id 兜底）"
        s_main = s.split("if not _pushdown_ok and _scene_filter:")[0]
        assert 'pipelines = [p for p in pipelines if str(p.get("scene_id") or "") == _scene_filter]' not in s_main, \
            "主路径不应保留「先建全量再过滤」的旧实现"

    def test_fallback_rescopes_by_scene(self):
        s = _src()
        assert "if not _pushdown_ok and _scene_filter:" in s, \
            "下推失败回落全仓时必须按场景收口，否则场景页显示所有流水线"
        tail = s.split("if not _pushdown_ok and _scene_filter:")[1]
        assert 'pipelines = [p for p in pipelines if str(p.get("scene_id") or "") == _scene_filter]' in tail.split("\n\n")[0], \
            "fallback 分支应按 pipeline.scene_id 过滤"

    def test_no_window_function(self):
        s = _src()
        assert "ROW_NUMBER()" not in s, \
            "窗口函数是 MySQL 8.0 才有的，5.7 会 1064 → 整块下推失败退化成全仓"

    def test_build_only_window(self):
        s = _src()
        assert "for iid in (_win_ids if _pushdown_ok else issue_ids)]" in s, \
            "流水线构建应只跑窗口内 issue，且下推失败时回落 issue_ids"

    def test_stats_from_aggregate(self):
        s = _src()
        assert "history_total = _issues_total - 1" in s, "history_total 应来自聚合计数"
        assert "len(_failed_ids) if _pushdown_ok" in s, "failed_count 应来自聚合失败集合"

    def test_tasks_without_events_index_friendly(self):
        s = _src()
        assert "NOT EXISTS (SELECT 1 FROM events e" in s, "任务无事件提示应改索引友好的 NOT EXISTS"
        assert "if _iid not in issue_ids:" not in s, "不要再用 list 线性查找（平方级）"

    def test_query_param_not_clobbered(self):
        s = _src()
        assert 'scene_id = ""\n    pipeline_config' not in s
        assert "_scene_cfg_id" in s


def _window(rows, scene, need):
    if scene:
        rows = [r for r in rows if r[2] == scene]
    rows = sorted(rows, key=lambda r: r[1], reverse=True)
    return [r[0] for r in rows[:need]], len(rows)


def _rows():
    rows = [(f"#{i}", 1000 - i, "A") for i in range(1, 26)]
    rows += [(f"#{i}", 1000 - i, "B") for i in range(26, 34)]
    return rows


class TestWindowSemantics:
    def test_first_page_active_plus_history(self):
        ids, total = _window(_rows(), "A", 1 + 0 + 10)
        assert total == 25 and len(ids) == 11
        assert ids[0] == "#1" and ids[1] == "#2", "active 应为最新，其后是历史窗口"

    def test_second_page(self):
        ids, total = _window(_rows(), "A", 1 + 10 + 10)
        assert len(ids) == 21 and ids[-1] == "#21"

    def test_scene_isolation(self):
        ids, total = _window(_rows(), "B", 1 + 0 + 10)
        assert total == 8 and all(int(i[1:]) >= 26 for i in ids)

    def test_unknown_scene_empty(self):
        ids, total = _window(_rows(), "ZZZ", 11)
        assert ids == [] and total == 0

    def test_no_scene_keeps_all(self):
        ids, total = _window(_rows(), "", 51)
        assert total == 33 and len(ids) == 33
