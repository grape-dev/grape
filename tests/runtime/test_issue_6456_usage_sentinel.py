"""Issue #6456：缺模型名用量行的展示契约回归。

1. 读侧哨兵不短路「配置模型回落」：task_model_summary 对 key/raw 皆无效的
   用量行保持 skip 语义——runtime 配了 model_name 时事件详情/日志弹窗
   显示配置真名（source='config'），而不是 unknown（source='usage'）。
2. 后端哨兵不直出展示面：引擎面板 recent_models 不出现字面 unknown 行，
   拿不到真名时由前端 i18n 占位（recent_models_empty / model_unknown）。
3. atomcode 无 tomllib（Python 3.10 worker）时正则兜底须识别
   [default_provider] 段内 model，注册期模型名不因解释器版本静默缺失。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import llm_usage as lu


def _make_task(task_id: str, runtime_id: int = 7):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
            " repo_key, agent_type, user_id, status, usage_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "sess-" + task_id, runtime_id, "p", "gitcode:org/repo", "coding", 42,
             "completed", "{}"))
        db.commit()


def _make_runtime(runtime_id: int, name: str, model_name: str = ""):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (runtime_id,))
        c.execute(
            "INSERT INTO agent_runtimes (id, credential_id, name, model_name) VALUES (?,?,?,?)",
            (runtime_id, 0, name, model_name))
        db.commit()


def _insert_usage_row(task_id: str, seq: int, m_key: str, m_raw: str,
                       i: int, o: int, engine_id: int = 0):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_llm_usage (dedup_key, task_id, seq, turn, source, run_id,"
            " run_kind, engine_id, model_raw, model_key, input_tokens, output_tokens)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"{task_id}:{seq}", task_id, seq, seq, "hermes", task_id, "task",
             engine_id, m_raw, m_key, i, o))
        db.commit()


def _cleanup(task_id: str, runtime_id: int = 0):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM obs_llm_usage WHERE task_id=? OR engine_id=?", (task_id, runtime_id))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        if runtime_id:
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (runtime_id,))
        db.commit()


class TestConfigFallbackNotShortcircuited:
    """缺模型名用量行不进入 usage 聚合，配置回落层保持可达。"""

    def test_missing_model_rows_fall_back_to_configured_model(self):
        """runtime 配 model_name + 仅缺模型名用量行 → source='config'、model=配置真名。"""
        tid = "t_6456_cfg_config"
        rid = 6456001
        _make_task(tid, runtime_id=rid)
        _make_runtime(rid, "rt-6456-cfg", model_name="claude-sonnet-4-5")
        _insert_usage_row(tid, 1, "", "", 10, 5, engine_id=rid)
        _insert_usage_row(tid, 2, "unknown", "unknown", 7, 3, engine_id=rid)
        try:
            s = lu.task_model_summary(tid, rid)
            assert s == {"model": "claude-sonnet-4-5", "source": "config", "models": [],
                         "usage_present": True}, s
        finally:
            _cleanup(tid, rid)

    def test_mixed_rows_keep_real_usage_model_priority(self):
        """真实模型行仍在时 usage 优先；哨兵行不折算进 top 列表。"""
        tid = "t_6456_cfg_mix"
        rid = 6456002
        _make_task(tid, runtime_id=rid)
        _make_runtime(rid, "rt-6456-cfgmix", model_name="claude-sonnet-4-5")
        _insert_usage_row(tid, 1, "glm-5.3", "glm-5.3", 100, 50, engine_id=rid)
        _insert_usage_row(tid, 2, "", "", 10, 5, engine_id=rid)
        try:
            s = lu.task_model_summary(tid, rid)
            assert s["source"] == "usage" and s["model"] == "glm-5.3"
            assert [m["model"] for m in s["models"]] == ["glm-5.3"], s
        finally:
            _cleanup(tid, rid)

    def test_no_config_no_usage_still_unknown(self):
        """哨兵行被跳过后既无 usage 又无配置 → model=''、source='unknown'（前端占位）。"""
        tid = "t_6456_cfg_none"
        rid = 6456003
        _make_task(tid, runtime_id=rid)
        _make_runtime(rid, "rt-6456-cfgnone", model_name="")
        _insert_usage_row(tid, 1, "", "", 10, 5, engine_id=rid)
        try:
            s = lu.task_model_summary(tid, rid)
            assert s == {"model": "", "source": "unknown", "models": [],
                         "usage_present": True}, s
        finally:
            _cleanup(tid, rid)

    def test_raw_only_rows_still_counted(self):
        """model_key 无效但 model_raw 有真名 → 回落 raw 进聚合（不动这条既有语义）。"""
        tid = "t_6456_cfg_raw"
        _make_task(tid)
        _insert_usage_row(tid, 1, "unknown", "deepseek-v4", 40, 20)
        try:
            s = lu.task_model_summary(tid)
            assert s["source"] == "usage" and s["model"] == "deepseek-v4", s
        finally:
            _cleanup(tid)


class TestNoModelStateForCollectedRowsWithoutNames:
    """已落台账但行全部缺模型名的任务 → no_model，不再误报 missing（未采集）。

    用量行存在这件事由 task_model_summary 的 usage_present 信号承载；
    engine_model_state 用它区分「已采集缺名」与「一行都没落」。
    """

    def test_summary_reports_usage_present_for_sentinel_only_rows(self):
        tid = "t_6456_nomodel"
        _make_task(tid)
        _insert_usage_row(tid, 1, "", "", 10, 5)
        _insert_usage_row(tid, 2, "unknown", "unknown", 7, 3)
        try:
            s = lu.task_model_summary(tid)
            assert s["usage_present"] is True
            assert s["model"] == "" and s["source"] == "unknown"
        finally:
            _cleanup(tid)

    def test_summary_no_rows_reports_usage_present_false(self):
        tid = "t_6456_norows"
        _make_task(tid)
        try:
            s = lu.task_model_summary(tid)
            assert s["usage_present"] is False
        finally:
            _cleanup(tid)

    def test_state_machine_no_model_wins_over_missing_and_pending(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        # 用量已落行、名字全缺：completed 不是「未采集」，running 也不是「待采集」
        assert engine_model_state("completed", "t", [], "hwcloud", True) == "no_model"
        assert engine_model_state("running", "t", [], "hwcloud", True) == "no_model"
        assert engine_model_state("failed", "t", [], "hwcloud", True) == "no_model"
        # 一行都没落（usage_present=False）维持原状态集
        assert engine_model_state("completed", "t", [], "hwcloud", False) == "missing"
        assert engine_model_state("running", "t", [], "hwcloud", False) == "pending"

    def test_state_machine_collected_still_wins_over_no_model(self):
        from src.domains.runtime.engine.model_state import engine_model_state
        assert engine_model_state("completed", "t", [{"model": "m"}], "hwcloud", True) == "collected"


class TestAtomcodeRuntimeGetEnv:
    """atomcode 子进程环境基线：get_env 必须挂在 AtomCodeRuntime 上。

    基类 AgentRuntime.get_env 返回 {}——类体丢失该方法时子进程以空环境启动，
    HOME/PATH 与 DEVOPS_SKILLS_DIR 全部丢失且无任何异常。
    """

    def test_get_env_lives_in_class_dict(self):
        from src.domains.runtime.engine.atomcode import AtomCodeRuntime
        from src.domains.runtime.engine.base import AgentRuntime
        assert "get_env" in AtomCodeRuntime.__dict__, \
            "get_env 不在 AtomCodeRuntime 类体上（模块级函数插进类体中间会吞掉它）"
        assert AtomCodeRuntime.get_env is not AgentRuntime.get_env

    def test_get_env_carries_environ_and_skills_dir(self):
        from src.domains.runtime.engine.atomcode import AtomCodeRuntime
        env = AtomCodeRuntime().get_env()
        assert env.get("DEVOPS_SKILLS_DIR"), env
        assert env.get("PATH"), env

    def test_registry_backends_get_env_carry_environ_and_skills_dir(self):
        """注册表内每个引擎的 backend.get_env 必须继承调用方环境并带 DEVOPS_SKILLS_DIR。

        基类 AgentRuntime.get_env 返回 {}：类体丢失 get_env（如模块级函数插进
        类体中间）会让子进程以空环境启动，HOME/PATH/技能目录全部静默丢失。
        例外：mock-acp 文档声明 env-less（不消费凭据/技能）；descriptor 先行、
        backend 未实现的引擎（cursor）跳过。
        """
        from src.domains.runtime.engine.descriptor import get_registry
        from src.domains.runtime.agents.executor import _BACKENDS
        skip = {"mock-acp"}
        problems = []
        for name in sorted(get_registry().all()):
            backend = _BACKENDS.get(name)
            if backend is None or name in skip:
                continue
            env = backend.get_env()
            if not env.get("PATH"):
                problems.append((name, "missing PATH"))
            elif not env.get("DEVOPS_SKILLS_DIR"):
                problems.append((name, "missing DEVOPS_SKILLS_DIR"))
        assert not problems, problems

    def test_pending_self_report_maps_to_pending(self):
        """kernel ACTIVE 词表里的 pending_self_report（executor 写入的主控停机中间态）
        必须落在 pending 而不是 missing——词表单源后此项随 kernel 自动跟进。"""
        from src.domains.runtime.engine.model_state import engine_model_state
        assert engine_model_state("pending_self_report", "t", [], "hwcloud", False) == "pending"


class TestEnginePanelDropsSentinelRows:
    """recent_models 不输出字面 unknown 行；空则前端走 recent_models_empty。"""

    def test_recent_models_excludes_unknown_rows(self):
        from src.domains.mgmt.routes.settings import _recent_models_by_runtime
        rid = 6456011
        _make_runtime(rid, "rt-6456-panel")
        _insert_usage_row("t_6456_panel_a", 1, "unknown", "unknown", 430, 10, engine_id=rid)
        _insert_usage_row("t_6456_panel_b", 2, "", "", 6, 1, engine_id=rid)
        _insert_usage_row("t_6456_panel_c", 3, "glm-5.3", "glm-5.3", 5, 2, engine_id=rid)
        try:
            out = _recent_models_by_runtime([rid])
            models = [r["model"] for r in out.get(rid, [])]
            assert models == ["glm-5.3"], models
        finally:
            _cleanup("t_6456_panel_a", rid)
            _cleanup("t_6456_panel_b", rid)
            _cleanup("t_6456_panel_c", rid)

    def test_recent_models_all_unknown_returns_empty_for_placeholder(self):
        """只有哨兵行时返回空列表——前端渲染 recent_models_empty，不再显示 unknown。"""
        from src.domains.mgmt.routes.settings import _recent_models_by_runtime
        rid = 6456012
        _make_runtime(rid, "rt-6456-panelonly")
        _insert_usage_row("t_6456_panel_d", 1, "unknown", "unknown", 430, 10, engine_id=rid)
        _insert_usage_row("t_6456_panel_e", 2, "", "", 6, 1, engine_id=rid)
        try:
            out = _recent_models_by_runtime([rid])
            assert out.get(rid, []) == [], out.get(rid)
        finally:
            _cleanup("t_6456_panel_d", rid)
            _cleanup("t_6456_panel_e", rid)

    def test_recent_models_raw_fallback_kept(self):
        """unknown 键 + 真名 raw 的行仍回落 raw 进面板（既有回落语义不动）。"""
        from src.domains.mgmt.routes.settings import _recent_models_by_runtime
        rid = 6456013
        _make_runtime(rid, "rt-6456-panelraw")
        _insert_usage_row("t_6456_panel_f", 1, "unknown", "deepseek-v4-flash", 8, 2, engine_id=rid)
        _insert_usage_row("t_6456_panel_g", 2, "unknown", "unknown", 430, 10, engine_id=rid)
        try:
            out = _recent_models_by_runtime([rid])
            assert [r["model"] for r in out.get(rid, [])] == ["deepseek-v4-flash"], out.get(rid)
        finally:
            _cleanup("t_6456_panel_f", rid)
            _cleanup("t_6456_panel_g", rid)


class TestAtomcode310TomlFallback:
    """无 tomllib（Python 3.10 worker）时兜底须读出 [default_provider].model。"""

    def test_default_provider_table_parsed_without_tomllib(self, tmp_path, monkeypatch):
        import importlib.abc

        class _NoTomllib(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path, target=None):
                if fullname == "tomllib":
                    raise ImportError("blocked: simulate Python 3.10 (no tomllib)")
                return None

        monkeypatch.setenv("HOME", str(tmp_path))
        d = tmp_path / ".atomcode"
        d.mkdir()
        (d / "config.toml").write_text(
            '[default_provider]\nmodel = "glm-5.3"\n', encoding="utf-8")
        import sys
        monkeypatch.setattr(sys, "meta_path", [_NoTomllib(), *sys.meta_path])
        sys.modules.pop("tomllib", None)
        from src.domains.runtime.engine import engine_model as em
        assert em._atomcode_model() == "glm-5.3"


class TestEventDetailEngineModelE2E:
    """端到端：/api/events/detail/{seq} 的 engine_model 在仅有缺模型名用量行时
    走配置回落（source='config'、model=<配置真名>）。"""

    def _seed(self, seq, tid, rid):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            c.execute(
                "INSERT INTO events (seq, repo_key, event_type, agent_type, title, payload,"
                " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (seq, "gitcode:org/repo", "a2a_event", "coding", "t", "{}",
                 "completed", "2026-12-10T10:00:00Z"))
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq,"
                " prompt, repo_key, agent_type, user_id, status, usage_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (tid, "sess-e2e", rid, seq, "p", "gitcode:org/repo", "coding", 42,
                 "completed", "{}"))
            db.commit()

    def test_engine_model_falls_back_to_configured_name(self):
        from unittest.mock import patch
        from src.domains.runtime.routes.events import get_event_detail
        seq, tid, rid = 6456999, "t_6456_e2e", 6456021
        _make_task(tid, runtime_id=rid)
        _make_runtime(rid, "rt-6456-e2e", model_name="claude-sonnet-4-5")
        self._seed(seq, tid, rid)
        _insert_usage_row(tid, 1, "", "", 10, 5, engine_id=rid)
        user = {"username": "test", "managed_repos": ["gitcode:org/repo"]}
        try:
            with patch("src.api.deps.check_repo_access", return_value=None):
                d = get_event_detail(seq, user)
            assert d["engine_model"] == "claude-sonnet-4-5", d.get("engine_model")
            assert d["engine_model_source"] == "config", d.get("engine_model_source")
        finally:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM events WHERE seq=?", (seq,))
                db.commit()
            _cleanup(tid, rid)


class TestGuardMarkerOwnership:
    """skipif(zstd) 守卫必须盖在真实依赖 zstd CLI 的解析类上（PR #3582 F2 复防）。"""

    def test_zstd_skipif_lands_on_aishell_parse_class_only(self):
        import importlib.util
        p = os.path.join(os.path.dirname(__file__), "test_engine_model_issue865.py")
        spec = importlib.util.spec_from_file_location("_em865_guard", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        def _has_skipif(cls):
            marks = getattr(cls, "pytestmark", [])
            return any(getattr(m, "name", None) == "skipif" for m in marks)

        assert _has_skipif(mod.TestAishellSessionUsageParse)
        # 状态机/hwcloud 兜底两类不依赖 zstd CLI：带上 skipif = 回归被静默跳过
        assert not _has_skipif(mod.TestEventEngineModelState)
        assert not _has_skipif(mod.TestHwcloudLogFallback)


class TestModelStateFrontendKeySync:
    """后端 model_state 状态集与前端 MODEL_STATE_KEYS 对齐守卫（PR #3582 O2）。"""

    def test_backend_states_cover_frontend_keys(self):
        import re
        backend = os.path.join(os.path.dirname(__file__), "..", "..", "src",
                               "domains", "runtime", "engine", "model_state.py")
        vue = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api",
                           "frontend", "app", "src", "views", "EventView.vue")
        b_src = open(backend, encoding="utf-8").read()
        v_src = open(vue, encoding="utf-8").read()
        backend_states = set(re.findall(r'return "([a-z_]+)"', b_src))
        # 行内三元里的终态也计入（interrupted / missing）
        backend_states |= set(re.findall(r'"(interrupted|missing)"', b_src))
        m = re.search(r"MODEL_STATE_KEYS = \{(.*?)\n\}", v_src, re.S)
        assert m, "EventView.vue 的 MODEL_STATE_KEYS 块缺失"
        frontend_keys = set(re.findall(r"^  ([a-z_]+):", m.group(1), re.M))
        # collected 是「有模型名直接渲染」，前端不需要文案键
        assert frontend_keys == backend_states - {"collected"}
