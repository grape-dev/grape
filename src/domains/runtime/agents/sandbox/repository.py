from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Callable

from src.kernel.sandbox_states import LIVE_SANDBOX_STATES

log = logging.getLogger(__name__)


class SandboxRepository:

    def __init__(self, session_factory=None):
        self._session_factory = session_factory

    def _get_session(self):
        if self._session_factory:
            return self._session_factory()
        from src.kernel.session_manager import db, db_lock
        return db, db_lock

    @contextmanager
    def _read_cursor(self):
        if self._session_factory:
            db, guard = self._get_session()
            with guard:
                yield db.cursor()
            return
        from src.kernel.bulk_read import reader
        with reader("runtime") as c:
            yield c

    def query_task_context(self, task_id: str) -> tuple[str, str, int]:
        if not task_id:
            return "", "", 0
        try:
            with self._read_cursor() as c:
                c.execute(
                    "SELECT issue_id, repo_key, user_id FROM agent_tasks WHERE id=?",
                    (task_id,),
                )
                row = c.fetchone()
            if row:
                return row[0] or "", row[1] or "", row[2] or 0
            log.warning(f"repository: task {task_id} not found in agent_tasks")
        except Exception as e:
            log.warning(f"repository: query_task_context failed: {e}")
            raise
        return "", "", 0

    def query_llm_env(self, user_id: int, engine_type: str = "") -> dict[str, str]:
        if not user_id:
            return {}
        try:
            db, db_lock = self._get_session()
            from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
            with db_lock:
                c = db.cursor()
                row = select_llm_cred(c, user_id, engine_type)
            if row:
                return {
                    "_LLM_PROVIDER": row[0],
                    "_LLM_API_KEY": row[1],
                    "_LLM_BASE_URL": row[2],
                    "_LLM_MODEL": row[3],
                }
        except Exception as e:
            log.warning(f"repository: query_llm_env failed: {e}")
        return {}

    def query_sandbox_config(self, runtime_id: int, engine_name: str) -> tuple[str, str]:
        try:
            from src.domains.mgmt import public as _mg_mode
            row = _mg_mode.engine_sandbox_mode(runtime_id, engine_name)
            if row:
                return row[0] or "", row[1] or ""
        except Exception as e:
            log.warning(f"repository: query_sandbox_config failed: {e}")
        return "", ""

    def query_runtime_info(self, runtime_id: int) -> dict:
        try:
            import json as _json
            with self._read_cursor() as c:
                c.execute("SELECT runtime_info FROM agent_runtimes WHERE id=?", (runtime_id,))
                row = c.fetchone()
            if row and row[0]:
                return _json.loads(row[0])
        except Exception as e:
            log.warning(f"repository: query_runtime_info failed: {e}")
        return {}

    def query_sandbox_template(self, engine_name: str, runtime_id: int | None = None,
                               provider_id: str = "") -> tuple[str, str]:
        """解析 (template_id, platform)。

        ``provider_id`` 非空 = 按任务 provider 作用域解析：候选只认同 provider 的
        模板行，且不再回退到「任意启用 provider」——跨 provider 取模板会让任务
        拿到别的平台模板 id（Issue #24：DevBox 任务被次 provider 的失效模板拖失败）。
        """
        try:
            db, db_lock = self._get_session()
            with db_lock:
                c = db.cursor()
                _scope_pid = str(provider_id or "").strip()
                if engine_name:
                    from src.domains.runtime.agents.sandbox.backends import get_cloud_platforms, get_adapter
                    _cloud_platforms = sorted(
                        get_cloud_platforms(),
                        key=lambda p: getattr(get_adapter(p), "priority", 100),
                    )
                    if _cloud_platforms:
                        from src.domains.mgmt import public as _mg_tpl
                        _prio = {p_: i for i, p_ in enumerate(_cloud_platforms)}
                        _cands = _mg_tpl.sandbox_template_candidates(f'%"{engine_name}"%')
                        if _scope_pid:
                            _cands = [x for x in (_cands or [])
                                      if str(x[1] or "") == _scope_pid]
                        if _cands:
                            _exact = f'["{engine_name}"]'
                            _platform_cache: dict[str, str] = {}

                            def _platform(x):
                                _pid = x[1]
                                if _pid not in _platform_cache:
                                    _platform_cache[_pid] = _mg_tpl.sandbox_provider_platform(_pid) or ""
                                return _platform_cache[_pid]

                            def _rank(x):
                                return (_prio.get(_platform(x), 999), 0 if x[2] == _exact else 1)

                            _best_rank = min(_rank(x) for x in _cands)
                            _tied = [x for x in _cands if _rank(x) == _best_rank]
                            _top = max(_tied, key=lambda x: str(x[3] or ""))
                            return _top[0] or "", _platform(_top) or ""
                if _scope_pid:
                    # 作用域内无可用模板：返回空，由调用方判 provider 不可用，
                    # 绝不跨 provider 兜底（否则就是本次事故的「次 provider」）。
                    return "", ""
                from src.domains.runtime.agents.sandbox.backends import get_cloud_platforms as _get_cp
                _cloud_list = _get_cp()
                if not _cloud_list:
                    return "", ""
                # 表归 mgmt：两个分支都有现成 public 原语（单点 + 任意行兜底）
                from src.domains.mgmt import public as _mg_esc
                if runtime_id is not None and engine_name:
                    _sp = _mg_esc.engine_sandbox_provider_of(runtime_id, engine_name, _cloud_list)
                else:
                    _sp = _mg_esc.any_engine_sandbox_provider(_cloud_list)
                if _sp:
                    return "", _sp
        except Exception:
            pass
        return "", ""

    def make_db_state_reporter(self) -> Callable:
        def _reporter(*, state, sandbox_id="", issue_id="", repo_key="",
                      provider="", last_refresh_at="", agent_installed=None):
            from datetime import datetime, timezone
            _ts = datetime.now(timezone.utc).isoformat()
            try:
                db, db_lock = self._get_session()
                with db_lock:
                    c = db.cursor()
                    if state == "creating":
                        from src.kernel.sandbox_uid import new_row_uid as _nru
                        c.execute(
                            "INSERT OR IGNORE INTO grape_t_cloud_sandboxes "
                            "(id, issue_id, repo_key, sandbox_id, provider, state, created_at, last_refresh_at, agent_installed) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                            (_nru(), issue_id, repo_key, sandbox_id, provider, state, _ts, _ts),
                        )
                        if sandbox_id:
                            c.execute(
                                "UPDATE grape_t_cloud_sandboxes SET provider=?, state=?, last_refresh_at=? "
                                "WHERE sandbox_id=?",
                                (provider, state, _ts, sandbox_id),
                            )
                    else:
                        # 活着声明只能推进 live 行：非 live 的 killed / kill_failed / lost /
                        # stale / orphaned 是已终结或杀箱待重试，续租把它们写回 running 会让
                        # sweeper 的重试杀箱失去对象（CS7-10）。killed 是终态声明、单调收敛，
                        # 不受此限。先读一次台账拿出结论，再在 UPDATE 上重述同一条守卫——
                        # 读与写是两条语句，跨进程的 sweeper 可能恰好落在两者之间。
                        if state in LIVE_SANDBOX_STATES and sandbox_id:
                            c.execute("SELECT state FROM grape_t_cloud_sandboxes "
                                      "WHERE sandbox_id=?", (sandbox_id,))
                            _row = c.fetchone()
                            _cur = str((_row[0] if _row else "") or "")
                            if _cur and _cur not in LIVE_SANDBOX_STATES:
                                log.warning(f"db_state_reporter: {state} report skipped for "
                                            f"{sandbox_id}: ledger state={_cur}")
                                return {"skipped": True, "state": _cur}
                        _live = tuple(sorted(LIVE_SANDBOX_STATES))
                        _guard = ""
                        _guard_args: tuple = ()
                        if state in LIVE_SANDBOX_STATES:
                            _guard = f" AND state IN ({','.join('?' * len(_live))})"
                            _guard_args = _live
                        if last_refresh_at:
                            c.execute(
                                "UPDATE grape_t_cloud_sandboxes SET state=?, last_refresh_at=? "
                                "WHERE sandbox_id=?" + _guard,
                                (state, last_refresh_at, sandbox_id) + _guard_args,
                            )
                        else:
                            c.execute(
                                "UPDATE grape_t_cloud_sandboxes SET state=? "
                                "WHERE sandbox_id=?" + _guard,
                                (state, sandbox_id) + _guard_args,
                            )
                        if agent_installed is not None:
                            c.execute(
                                "UPDATE grape_t_cloud_sandboxes SET agent_installed=? "
                                "WHERE sandbox_id=?" + _guard,
                                (agent_installed, sandbox_id) + _guard_args,
                            )
                    db.commit()
            except Exception as e:
                log.error(f"db_state_reporter failed: {e}")
                raise
            return {"skipped": False, "state": state}
        return _reporter
