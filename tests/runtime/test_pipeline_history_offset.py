import os, sys
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from unittest.mock import patch, MagicMock


def _make_result(**kw):
    return kw


class TestHistoryOffsetSource:

    def test_source_contains_offset_fields(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..",
                         "src", "domains", "runtime", "routes", "pipeline.py")
        src = open(p, encoding="utf-8").read()
        assert "history_offset: int = Query(0" in src, "缺少 history_offset 查询参数"
        assert '"history_offset": _offset' in src, "返回体缺少 history_offset 字段"
        assert '"history_has_more": _has_more' in src, "返回体缺少 history_has_more 字段"

    def test_source_offset_clamped(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..",
                         "src", "domains", "runtime", "routes", "pipeline.py")
        src = open(p, encoding="utf-8").read()
        assert "_offset = min(max(int(history_offset or 0), 0), history_total)" in src, \
            "history_offset 应被 clamp 到 [0, history_total]"


class TestHistorySlicingSemantics:

    def _slice(self, n_pipelines, history_limit, history_offset):
        pipelines = list(range(n_pipelines))
        active = pipelines[0] if pipelines else None
        history_total = len(pipelines) - 1 if len(pipelines) > 1 else 0
        _offset = min(max(int(history_offset or 0), 0), history_total)
        _h_start = 1 + _offset
        _h_end = _h_start + history_limit
        history = pipelines[_h_start:_h_end] if len(pipelines) > 1 else []
        _has_more = (_offset + history_limit) < history_total
        return active, history, history_total, _has_more

    def test_default_offset_zero_unchanged(self):
        active, history, total, more = self._slice(584, 50, 0)
        assert active == 0
        assert len(history) == 50
        assert total == 583
        assert more is True

    def test_offset_returns_older_segment(self):
        active, history, total, more = self._slice(584, 100, 50)
        assert len(history) == 100
        assert history[0] == 51
        assert more is True

    def test_offset_beyond_total_clamped_and_exhausted(self):
        active, history, total, more = self._slice(584, 50, 10000)
        assert len(history) == 0
        assert more is False

    def test_last_segment_has_more_false(self):
        active, history, total, more = self._slice(584, 50, 533)
        assert len(history) == 50
        assert more is False

    def test_exact_fit_has_more_false(self):
        active, history, total, more = self._slice(151, 100, 50)
        assert more is False
        assert len(history) == 100


class TestFrontendIncremental:

    def test_pipeline_js_incremental_fetch(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..",
                         "src", "api", "frontend", "app", "src", "views", "Pipeline.vue")
        src = open(p, encoding="utf-8").read()
        assert "function ensurePage" in src, "缺少增量拉取函数"
        assert "history_offset=" in src, "前端应按 history_offset 增量拉取"
        assert "history_has_more" in src, "前端应消费 history_has_more"
        assert "history_total" in src, "分页总数应使用全量 history_total"

    def test_locales_loading_more(self):
        for lang in ("zh", "en"):
            p = os.path.join(os.path.dirname(__file__), "..", "..",
                             "src", "api", "frontend", "shell", "locales", lang, "pipeline.json")
            import json
            d = json.load(open(p, encoding="utf-8"))
            assert d.get("loading_more"), f"{lang} 缺少 loading_more 词条"
