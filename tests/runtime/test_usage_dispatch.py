"""B5 usage_collect 账本分派合一：账本模式值域改 descriptor 驱动。

盘点裁定（回执 B5 A类）：数据源差异属引擎 quirk 不描述化——读账本的
实现函数（_hermes_usage/_hwcloud_usage/_opencode_usage）留在代码；收敛
的是「哪个引擎走哪种账本模式」的分派知识：原 start/finish 里的
`engine == "hermes"` / `in ("hwcloud","aishell")` 名字分支，改为按
descriptor `usage.mode` 派发（alias 经 registry 归一：aishell → hwcloud）。
"""
import pytest


_MODES = ("none", "event_stream", "hermes_cumulative",
          "hwcloud_offset", "opencode_watermark",
          "aishell_dsh_watermark",   # arch 二期解析轨融合 mode
          "atomcode_session",        # Issue #6456：会话 .events 账本
          "dsh_session")             # Issue #6456：dsh 会话账本（~/.dsh/sessions）


class TestDescriptorUsageMode:
    def test_all_descriptors_have_usage_mode(self):
        """齐备性：防「新引擎漏配 usage.mode」半接入（值域内必选）。"""
        from src.domains.runtime.engine.descriptor import get_registry
        for name, d in get_registry().all().items():
            mode = d.get("usage", {}).get("mode")
            assert mode in _MODES, f"{name}: usage.mode 缺失或越值域: {mode!r}"

    def test_mode_matches_legacy_dispatch(self):
        """与原名字分支逐引擎对账（行为冻结期口径）。"""
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        want = {
            "aishell-dsh": "aishell_dsh_watermark",  # 二期解析轨已在 arch 基线落地（fused mode）
            "codex": "event_stream",
            "atomcode": "atomcode_session",  # Issue #6456：usage 直报缺模型名，改会话账本
            "hermes": "hermes_cumulative",
            "hwcloud": "hwcloud_offset",
            "opencode": "opencode_watermark",
            "codearts": "none",
            "cursor": "none",
            "dsh": "dsh_session",  # Issue #6456：usage.mode=none 时台账一行不写，改会话账本轨
        }
        for name, mode in want.items():
            assert reg.get(name)["usage"]["mode"] == mode, f"{name} usage.mode 漂移"

    def test_alias_resolves_to_hwcloud_mode(self):
        """aishell 是 hwcloud 的换名：registry 归一后账本模式一致（原
        `in ("hwcloud","aishell")` 分支的语义保留）。"""
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        assert reg.get("aishell")["canonical"] == "hwcloud"
        assert reg.get("aishell")["usage"]["mode"] == "hwcloud_offset"


class TestDispatchByNameGone:
    def test_start_finish_have_no_engine_name_branches(self):
        """分派知识已收 descriptor：start/finish 不得残留引擎名相等判定。"""
        import inspect
        from src.domains.runtime.engine import usage_collect
        for fn in (usage_collect.UsageCollector.start, usage_collect.UsageCollector.finish):
            src = inspect.getsource(fn)
            for name in ("hermes", "hwcloud", "aishell", "codex", "atomcode", "opencode"):
                assert f'== "{name}"' not in src, f"{fn.__name__} 残留名字分支: {name}"
                assert f'in ("{name}' not in src, f"{fn.__name__} 残留名字元组判定: {name}"

    def test_finish_dispatches_by_mode(self, monkeypatch):
        """finish 按 usage.mode 派发到既有账本实现（quirk 函数留代码）。"""
        from src.domains.runtime.engine import usage_collect
        called = []

        def _mark(tag):
            def _impl(self, *a, **kw):
                called.append(tag)
                return [{"via": tag}]
            return _impl

        monkeypatch.setattr(usage_collect.UsageCollector, "_hermes_usage", _mark("hermes"))
        monkeypatch.setattr(usage_collect.UsageCollector, "_hwcloud_usage", _mark("hwcloud"))
        monkeypatch.setattr(usage_collect.UsageCollector, "_opencode_usage", _mark("opencode"))

        assert usage_collect.UsageCollector("hermes").finish() == \
            [{"via": "hermes", "_tier": "ledger"}]  # hermes 账本优先（PR !2367 裁定）
        assert usage_collect.UsageCollector("hwcloud").finish() == \
            [{"via": "hwcloud", "_tier": "ledger"}]  # 直报为空 → 账本兜底（tier=ledger）
        assert usage_collect.UsageCollector("aishell").finish() == \
            [{"via": "hwcloud", "_tier": "ledger"}]
        assert usage_collect.UsageCollector("opencode").finish() == \
            [{"via": "opencode", "_tier": "ledger"}]
        # event_stream：走 _fed（finish 直返）
        uc = usage_collect.UsageCollector("codex")
        uc.feed("step_finish", {"usage": {"input": 1}})
        assert uc.finish() == [{"input": 1, "turn": 1}]
        # aishell_dsh_watermark / dsh_session：走会话账本轨（无会话文件时 fail-open 返回空）
        assert usage_collect.UsageCollector("aishell-dsh").finish() == []
        assert usage_collect.UsageCollector("dsh").finish() == []
        assert called == ["hermes", "hwcloud", "hwcloud", "opencode"]

    def test_start_dispatches_baseline_by_mode(self, monkeypatch):
        """start 按 usage.mode 记基线（累计/偏移源）；event_stream/none 无基线。"""
        from src.domains.runtime.engine import usage_collect
        called = []

        monkeypatch.setattr(usage_collect.UsageCollector, "_hermes_snapshot",
                            lambda self: {"snap": 1})
        monkeypatch.setattr(usage_collect.UsageCollector, "_hwcloud_offset",
                            lambda self: 123)
        monkeypatch.setattr(usage_collect.UsageCollector, "_opencode_watermark",
                            lambda self: {"wm": 9})

        uc = usage_collect.UsageCollector("hermes"); uc.start()
        assert uc._baseline == {"hermes_by_path": {"snap": 1}}  # #3904：按账本路径分账快照
        uc = usage_collect.UsageCollector("hwcloud"); uc.start()
        assert uc._baseline == {"hwcloud": 123}
        uc = usage_collect.UsageCollector("aishell"); uc.start()
        assert uc._baseline == {"hwcloud": 123}  # alias 归一后同一模式
        uc = usage_collect.UsageCollector("opencode"); uc.start()
        assert uc._baseline == {"opencode": {"wm": 9}}
        uc = usage_collect.UsageCollector("codex"); uc.start()
        assert uc._baseline == {}
        uc = usage_collect.UsageCollector("aishell-dsh"); uc.start()
        assert uc._baseline == {"aishell_dsh_records": 0}  # 二期水位：无会话文件=0
        uc = usage_collect.UsageCollector("dsh"); uc.start()
        assert uc._baseline == {"dsh_records": 0}  # dsh 水位：无会话文件=0（根在 ~/.dsh/sessions）


class TestAtomcodeSessionDispatch:
    """Issue #6456：atomcode 由 event_stream 改 atomcode_session（账本优先、直报兜底）。"""

    def test_start_records_per_file_watermark(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setattr(uc.UsageCollector, "_atomcode_sessions_root", lambda self: str(tmp_path))
        monkeypatch.setattr(uc, "parse_atomcode_session_usage", lambda c, sessions_root="": [
            {"input": 1, "output": 2, "_session_file": str(tmp_path / "a.events")},
        ])
        col = uc.UsageCollector("atomcode", cwd="/tmp/x")
        col.start()
        assert col._baseline == {"atomcode_by_file": {str(tmp_path / "a.events"): 1}}

    def test_ledger_first_fed_fallback(self, monkeypatch, tmp_path):
        """账本优先；老版本 CLI 不落会话文件（账本空）→ 退回直报（原行为）。"""
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setattr(uc.UsageCollector, "_atomcode_sessions_root", lambda self: str(tmp_path))
        # 账本可读：直报与账本同存时只取账本（防双计）
        monkeypatch.setattr(uc, "parse_atomcode_session_usage", lambda c, sessions_root="": [
            {"input": 10, "output": 20, "model": "glm-5.3", "_session_file": str(tmp_path / "a.events")},
        ])
        col = uc.UsageCollector("atomcode", cwd="/tmp/x")
        col.feed("step_finish", {"usage": {"input": 1, "output": 1}})
        recs = col.finish()
        assert [r["model"] for r in recs] == ["glm-5.3"]
        assert all(r.get("_tier") == "ledger" for r in recs)
        # 账本为空：退回直报
        monkeypatch.setattr(uc, "parse_atomcode_session_usage", lambda c, sessions_root="": [])
        col2 = uc.UsageCollector("atomcode", cwd="/tmp/x")
        col2.feed("step_finish", {"usage": {"input": 7, "output": 8}})
        recs2 = col2.finish()
        assert [(r["input"], r["output"]) for r in recs2] == [(7, 8)]
        assert all(r.get("_tier") == "fed" for r in recs2)

    def test_unknown_baseline_skips_ledger_not_double_counting(self, monkeypatch, tmp_path):
        """start() 基线解析失败（None）→ finish() 放弃账本截断改走直报兜底。

        旧行为：失败返回 {} → `if base:` 为假 → 全量历史会话用量当本次新增
        上报（resume/重试场景重复计费）（PR #3582 F3）。"""
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setattr(uc.UsageCollector, "_atomcode_sessions_root", lambda self: str(tmp_path))
        # start() 解析失败 → 基线 None；finish() 解析又能看到「历史」行
        _state = {"failed_once": False}
        def _boom(c, sessions_root=""):
            if not _state["failed_once"]:
                _state["failed_once"] = True
                raise RuntimeError("parse failed at start")
            return [{"input": 5, "output": 5, "_session_file": str(tmp_path / "old.events")}]
        monkeypatch.setattr(uc, "parse_atomcode_session_usage", _boom)
        col = uc.UsageCollector("atomcode", cwd="/tmp/x")
        col.start()
        assert col._baseline == {"atomcode_by_file": None}
        col.feed("step_finish", {"usage": {"input": 3, "output": 4}})
        recs = col.finish()
        # 5/5 的历史行不得混入；直报兜底仍然上报
        assert [(r["input"], r["output"]) for r in recs] == [(3, 4)]
        assert all(r.get("_tier") == "fed" for r in recs)


class TestDshSessionDispatch:
    """Issue #6456：dsh 由 none 改 dsh_session（~/.dsh/sessions 会话账本、账本优先）。

    dsh 事件流只有 usage 不带模型名（模型名在账本 assistant/message.data.message.
    source.model）——账本优先、直报兜底，与 atomcode_session 同一理由。
    """

    def test_watermark_reads_dsh_root(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        roots = []
        monkeypatch.setattr(uc.UsageCollector, "_dsh_sessions_root", lambda self: str(tmp_path))
        monkeypatch.setattr(uc, "parse_aishell_session_usage",
                            lambda c, s, sessions_root="", session_file="": roots.append(sessions_root) or [])
        col = uc.UsageCollector("dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        assert col._baseline == {"dsh_records": 0}
        assert roots == [str(tmp_path)]  # 水位按 ~/.dsh/sessions 根解析，不是 aishell 根

    def test_ledger_first_fed_fallback_and_watermark_skip(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        calls = []

        def _fake(c, s, sessions_root="", session_file=""):
            calls.append(sessions_root)
            # start 记水位时（第 1 次）会话已有 1 条历史记录；finish 解析时（第 2 次）
            # 2 条 → 只取水位之后的 1 条（resume 不重复计入历史轮次）
            return ([{"input": 1, "output": 1}] if len(calls) == 1
                    else [{"input": 1, "output": 1}, {"input": 5, "output": 6, "model": "glm-5.3"}])

        monkeypatch.setattr(uc.UsageCollector, "_dsh_sessions_root", lambda self: str(tmp_path))
        monkeypatch.setattr(uc, "parse_aishell_session_usage", _fake)
        col = uc.UsageCollector("dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        # 直报带 token 无模型名——账本可读时必须取账本（模型名只在账本）
        col.feed("step_finish", {"usage": {"input": 1, "output": 1}})
        recs = col.finish()
        assert [(r["input"], r["model"]) for r in recs] == [(5, "glm-5.3")]
        assert all(r.get("_tier") == "ledger" for r in recs)

        # 账本为空（CLI 不落会话文件）：退回直报
        monkeypatch.setattr(uc, "parse_aishell_session_usage",
                            lambda c, s, sessions_root="", session_file="": [])
        col2 = uc.UsageCollector("dsh", cwd="/tmp/x")
        col2.feed("step_finish", {"usage": {"input": 7, "output": 8}})
        recs2 = col2.finish()
        assert [(r["input"], r["output"]) for r in recs2] == [(7, 8)]
        assert all(r.get("_tier") == "fed" for r in recs2)

    def test_cloud_export_spec_uses_dsh_root(self, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        col = uc.UsageCollector("dsh", cwd="/tmp/x", session_id="s1",
                                sandbox_home=str(tmp_path), cloud=True)
        specs = col.ledger_export_specs()
        assert len(specs) == 1
        assert specs[0]["local_name"] == uc.UsageCollector.EXPORT_DSH_SESSION
        # 远端路径挂在沙箱 home 的 .dsh/sessions 下（不是 .aishell）
        assert specs[0]["remote_path"] == str(
            tmp_path / ".dsh" / "sessions" / "--tmp-x--" / "s1" / "session.v4.jsonl.zstd")

    def test_exported_dsh_session_parsed_on_finish(self, monkeypatch, tmp_path):
        """云沙箱：账本导出到本机镜像 → finish 按镜像文件解析。"""
        from src.domains.runtime.engine import usage_collect as uc
        seen = {}

        def _fake(c, s, sessions_root="", session_file=""):
            seen["session_file"] = session_file
            # start 记水位时无导出镜像（session_file 空）→ 0；finish 按镜像解析出记录
            return [{"input": 3, "output": 4, "model": "glm-5.3"}] if session_file else []

        monkeypatch.setattr(uc, "parse_aishell_session_usage", _fake)
        col = uc.UsageCollector("dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        assert col.accept_exported(uc.UsageCollector.EXPORT_DSH_SESSION, b"blob")
        recs = col.finish()
        assert seen["session_file"].endswith("dsh-session.v4.jsonl.zstd")
        assert [(r["input"], r["model"]) for r in recs] == [(3, "glm-5.3")]


class TestModeStrategyRegistry:
    """PR #3582 R2 收口：mode 的基线/抽取/导出单点注册于 _MODE_STRATEGIES。

    生命周期入口（start/finish/ledger_export_specs）查表分派——新增 mode 只
    在策略表登记一行，漏登记或漏声明都由键集对账红掉。
    """

    def test_registry_matches_descriptor_modes(self):
        from src.domains.runtime.engine import usage_collect as uc
        from src.domains.runtime.engine.descriptor import _USAGE_MODES
        assert set(uc._MODE_STRATEGIES) | {"none", "event_stream"} == set(_USAGE_MODES)

    def test_registry_entries_resolve_to_collector_methods(self):
        from src.domains.runtime.engine import usage_collect as uc
        for mode, st in uc._MODE_STRATEGIES.items():
            assert {"baseline", "extract"} <= set(st), mode
            for phase in ("baseline", "extract", "export"):
                if phase in st:
                    assert callable(getattr(uc.UsageCollector, st[phase], None)), (mode, phase)

    def test_lifecycle_dispatches_through_registry(self):
        """生命周期入口不再逐 mode 展开 if/elif（残留一处即红）。"""
        import inspect
        from src.domains.runtime.engine import usage_collect
        for fn in (usage_collect.UsageCollector.start,
                   usage_collect.UsageCollector.finish,
                   usage_collect.UsageCollector.ledger_export_specs):
            src = inspect.getsource(fn)
            for mode in _MODES:
                if mode in ("none", "event_stream"):
                    continue
                assert f'== "{mode}"' not in src, f"{fn.__name__} 残留 mode 分支: {mode}"


class TestAtomcodeUnclaimedSessionIO:
    """PR #3582 R1：未认领会话文件只读首行 header，不整读。"""

    def test_unclaimed_file_reads_header_line_only(self, monkeypatch, tmp_path):
        import builtins
        import json as _json
        from src.domains.runtime.engine import usage_collect as uc

        root = tmp_path / "sessions" / "sid-old"
        root.mkdir(parents=True)
        mine = tmp_path / "mine"
        mine.mkdir()
        header_other = _json.dumps({"type": "request_header",
                                    "header": {"cwd": str(tmp_path / "other")}})
        big_other = "\n".join(_json.dumps({"type": "usage", "prompt_tokens": 9,
                                           "completion_tokens": 9}) for _ in range(200))
        f_other = root / "other.events"
        f_other.write_text(header_other + "\n" + big_other + "\n", encoding="utf-8")
        header_mine = _json.dumps({"type": "request_header",
                                   "header": {"cwd": str(mine)},
                                   "model": "glm-5.3"})
        f_mine = root / "mine.events"
        f_mine.write_text(header_mine + "\n" +
                          _json.dumps({"type": "usage", "prompt_tokens": 5,
                                       "completion_tokens": 2}) + "\n", encoding="utf-8")

        counts = {}
        real_open = builtins.open

        class _Counting:
            def __init__(self, fh, path):
                self._fh, self._n, self._p = fh, 0, path

            def readline(self):
                d = self._fh.readline()
                self._n += len(d)
                return d

            def read(self):
                d = self._fh.read()
                self._n += len(d)
                return d

            def __enter__(self):
                return self

            def __exit__(self, *a):
                counts[self._p] = counts.get(self._p, 0) + self._n
                return self._fh.__exit__(*a)

        def counting_open(file, mode="r", *a, **kw):
            fh = real_open(file, mode, *a, **kw)
            if str(file).endswith(".events"):
                return _Counting(fh, str(file))
            return fh

        monkeypatch.setattr(builtins, "open", counting_open)
        recs = uc.parse_atomcode_session_usage(str(mine),
                                               sessions_root=str(tmp_path / "sessions"))
        assert [(r["model"], r["input"]) for r in recs] == [("glm-5.3", 5)]
        # 未认领文件只花一次 readline：读量不得超出首行；整读则远大于首行
        assert counts[str(f_other)] <= len(header_other) + 2, counts


class TestAtomcodeSessionCwdClaim:
    """PR #3582 复审 Optional：首行 request_header 无 cwd 是「不可判定」，不是「不认领」。

    header 不带 cwd 时首行无法判定会话归属，按 docstring 应整读 fail-open——
    后续行的 header 仍能认领本任务会话。若按首行无 cwd 直接丢弃，该会话的
    token 与模型名静默漏计（采集合计偏小且无告警）。
    """

    def test_header_without_cwd_does_not_discard_session(self, tmp_path):
        import json as _json
        from src.domains.runtime.engine import usage_collect as uc

        mine = tmp_path / "mine"
        mine.mkdir()
        root = tmp_path / "sessions" / "sid"
        root.mkdir(parents=True)
        lines = [
            _json.dumps({"type": "request_header", "header": {}, "model": "glm-5.3"}),
            _json.dumps({"type": "request_header", "header": {"cwd": str(mine)},
                         "model": "glm-5.3"}),
            _json.dumps({"type": "usage", "prompt_tokens": 5, "completion_tokens": 2}),
        ]
        (root / "s.events").write_text("\n".join(lines) + "\n", encoding="utf-8")

        recs = uc.parse_atomcode_session_usage(str(mine),
                                              sessions_root=str(tmp_path / "sessions"))
        assert [(r["model"], r["input"]) for r in recs] == [("glm-5.3", 5)]
