import pytest


_MODES = ("none", "event_stream", "hermes_cumulative",
          "hwcloud_offset", "opencode_watermark",
          "aishell_dsh_watermark",
          "atomcode_session",
          "dsh_session")


class TestDescriptorUsageMode:
    def test_all_descriptors_have_usage_mode(self):
        from src.domains.runtime.engine.descriptor import get_registry
        for name, d in get_registry().all().items():
            mode = d.get("usage", {}).get("mode")
            assert mode in _MODES, f"{name}: usage.mode 缺失或越值域: {mode!r}"

    def test_mode_matches_legacy_dispatch(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        want = {
            "aishell-dsh": "aishell_dsh_watermark",
            "codex": "event_stream",
            "atomcode": "atomcode_session",
            "hermes": "hermes_cumulative",
            "hwcloud": "hwcloud_offset",
            "opencode": "opencode_watermark",
            "codearts": "none",
            "cursor": "none",
            "dsh": "dsh_session",
        }
        for name, mode in want.items():
            assert reg.get(name)["usage"]["mode"] == mode, f"{name} usage.mode 漂移"

    def test_alias_resolves_to_hwcloud_mode(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        assert reg.get("aishell")["canonical"] == "hwcloud"
        assert reg.get("aishell")["usage"]["mode"] == "hwcloud_offset"


class TestDispatchByNameGone:
    def test_start_finish_have_no_engine_name_branches(self):
        import inspect
        from src.domains.runtime.engine import usage_collect
        for fn in (usage_collect.UsageCollector.start, usage_collect.UsageCollector.finish):
            src = inspect.getsource(fn)
            for name in ("hermes", "hwcloud", "aishell", "codex", "atomcode", "opencode"):
                assert f'== "{name}"' not in src, f"{fn.__name__} 残留名字分支: {name}"
                assert f'in ("{name}' not in src, f"{fn.__name__} 残留名字元组判定: {name}"

    def test_finish_dispatches_by_mode(self, monkeypatch):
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
            [{"via": "hermes", "_tier": "ledger"}]
        assert usage_collect.UsageCollector("hwcloud").finish() == \
            [{"via": "hwcloud", "_tier": "ledger"}]
        assert usage_collect.UsageCollector("aishell").finish() == \
            [{"via": "hwcloud", "_tier": "ledger"}]
        assert usage_collect.UsageCollector("opencode").finish() == \
            [{"via": "opencode", "_tier": "ledger"}]
        uc = usage_collect.UsageCollector("codex")
        uc.feed("step_finish", {"usage": {"input": 1}})
        assert uc.finish() == [{"input": 1, "turn": 1}]
        assert usage_collect.UsageCollector("aishell-dsh").finish() == []
        assert usage_collect.UsageCollector("dsh").finish() == []
        assert called == ["hermes", "hwcloud", "hwcloud", "opencode"]

    def test_start_dispatches_baseline_by_mode(self, monkeypatch):
        from src.domains.runtime.engine import usage_collect
        called = []

        monkeypatch.setattr(usage_collect.UsageCollector, "_hermes_snapshot",
                            lambda self: {"snap": 1})
        monkeypatch.setattr(usage_collect.UsageCollector, "_hwcloud_offset",
                            lambda self: 123)
        monkeypatch.setattr(usage_collect.UsageCollector, "_opencode_watermark",
                            lambda self: {"wm": 9})

        uc = usage_collect.UsageCollector("hermes"); uc.start()
        assert uc._baseline == {"hermes_by_path": {"snap": 1}}
        uc = usage_collect.UsageCollector("hwcloud"); uc.start()
        assert uc._baseline == {"hwcloud": 123}
        uc = usage_collect.UsageCollector("aishell"); uc.start()
        assert uc._baseline == {"hwcloud": 123}
        uc = usage_collect.UsageCollector("opencode"); uc.start()
        assert uc._baseline == {"opencode": {"wm": 9}}
        uc = usage_collect.UsageCollector("codex"); uc.start()
        assert uc._baseline == {}
        uc = usage_collect.UsageCollector("aishell-dsh"); uc.start()
        assert uc._baseline == {"aishell_dsh_records": 0}
        uc = usage_collect.UsageCollector("dsh"); uc.start()
        assert uc._baseline == {"dsh_records": 0}


class TestAtomcodeSessionDispatch:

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
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setattr(uc.UsageCollector, "_atomcode_sessions_root", lambda self: str(tmp_path))
        monkeypatch.setattr(uc, "parse_atomcode_session_usage", lambda c, sessions_root="": [
            {"input": 10, "output": 20, "model": "glm-5.3", "_session_file": str(tmp_path / "a.events")},
        ])
        col = uc.UsageCollector("atomcode", cwd="/tmp/x")
        col.feed("step_finish", {"usage": {"input": 1, "output": 1}})
        recs = col.finish()
        assert [r["model"] for r in recs] == ["glm-5.3"]
        assert all(r.get("_tier") == "ledger" for r in recs)
        monkeypatch.setattr(uc, "parse_atomcode_session_usage", lambda c, sessions_root="": [])
        col2 = uc.UsageCollector("atomcode", cwd="/tmp/x")
        col2.feed("step_finish", {"usage": {"input": 7, "output": 8}})
        recs2 = col2.finish()
        assert [(r["input"], r["output"]) for r in recs2] == [(7, 8)]
        assert all(r.get("_tier") == "fed" for r in recs2)

    def test_unknown_baseline_skips_ledger_not_double_counting(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        monkeypatch.setattr(uc.UsageCollector, "_atomcode_sessions_root", lambda self: str(tmp_path))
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
        assert [(r["input"], r["output"]) for r in recs] == [(3, 4)]
        assert all(r.get("_tier") == "fed" for r in recs)


class TestDshSessionDispatch:

    def test_watermark_reads_dsh_root(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        roots = []
        monkeypatch.setattr(uc.UsageCollector, "_dsh_sessions_root", lambda self: str(tmp_path))
        monkeypatch.setattr(uc, "parse_aishell_session_usage",
                            lambda c, s, sessions_root="", session_file="": roots.append(sessions_root) or [])
        col = uc.UsageCollector("dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        assert col._baseline == {"dsh_records": 0}
        assert roots == [str(tmp_path)]

    def test_ledger_first_fed_fallback_and_watermark_skip(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        calls = []

        def _fake(c, s, sessions_root="", session_file=""):
            calls.append(sessions_root)
            return ([{"input": 1, "output": 1}] if len(calls) == 1
                    else [{"input": 1, "output": 1}, {"input": 5, "output": 6, "model": "glm-5.3"}])

        monkeypatch.setattr(uc.UsageCollector, "_dsh_sessions_root", lambda self: str(tmp_path))
        monkeypatch.setattr(uc, "parse_aishell_session_usage", _fake)
        col = uc.UsageCollector("dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        col.feed("step_finish", {"usage": {"input": 1, "output": 1}})
        recs = col.finish()
        assert [(r["input"], r["model"]) for r in recs] == [(5, "glm-5.3")]
        assert all(r.get("_tier") == "ledger" for r in recs)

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
        assert specs[0]["remote_path"] == str(
            tmp_path / ".dsh" / "sessions" / "--tmp-x--" / "s1" / "session.v4.jsonl.zstd")

    def test_exported_dsh_session_parsed_on_finish(self, monkeypatch, tmp_path):
        from src.domains.runtime.engine import usage_collect as uc
        seen = {}

        def _fake(c, s, sessions_root="", session_file=""):
            seen["session_file"] = session_file
            return [{"input": 3, "output": 4, "model": "glm-5.3"}] if session_file else []

        monkeypatch.setattr(uc, "parse_aishell_session_usage", _fake)
        col = uc.UsageCollector("dsh", cwd="/tmp/x", session_id="s1")
        col.start()
        assert col.accept_exported(uc.UsageCollector.EXPORT_DSH_SESSION, b"blob")
        recs = col.finish()
        assert seen["session_file"].endswith("dsh-session.v4.jsonl.zstd")
        assert [(r["input"], r["model"]) for r in recs] == [(3, "glm-5.3")]


class TestModeStrategyRegistry:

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
        assert counts[str(f_other)] <= len(header_other) + 2, counts


class TestAtomcodeSessionCwdClaim:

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
