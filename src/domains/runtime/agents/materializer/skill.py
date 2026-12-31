
import json
import math
import os
import re
import asyncio
import logging
import tempfile
import time

from src.domains.runtime.agents.common.skill_obs import (
    is_allowed_obs_candidate,
    is_allowed_primary_obs_url,
    is_retryable_obs_upload_error,
    obs_url_display,
    sanitize_obs_error_text,
)
from src.domains.runtime.engine.skill_materialize import (
    FALLBACK_FILENAME,
    SKILL_MD_FILENAME,
    _normalize_rel_path,
    classify_skill_entry,
    format_skill_materialize_failure,
    is_skill_text_file,
    parse_skill_md_references_text,
    read_skill_version_text,
    repull_registered_skill,
    resolve_materialized_dir,
    resolve_skill_tier,
    rewrite_prompt_skill_layout,
    skill_entry_text_readable,
    skill_fallback_notice_text,
    skill_recovery_hint_text,
    split_obs_reference,
    strip_utf8_bom_text,
    validate_skill_files,
)
from .skill_dir_guard import _DEFAULT_PROBE, resolve_skill_dir, verify_materialized_dir

log = logging.getLogger(__name__)


_SKILL_FILE_LINE_RE = re.compile(
    r"(Skill (?:file|文件)\s*[:：]\s*)(\S+?)/SKILL\.md")


def _is_entry_rel(rel: str) -> bool:
    v = str(rel).strip()
    while v.startswith("./"):
        v = v[2:]
    return v == SKILL_MD_FILENAME


class MaterializeStage:
    SKILL_UPLOADED = "skill_uploaded"
    SKILL_UPLOAD_FAIL = "skill_upload_fail"
    SKILL_MATERIALIZED = "skill_materialized"
    SKILL_MATERIALIZE_FAIL = "skill_materialize_fail"
    SKILL_FAIL = "skill_fail"
    PROJECT_INFO_MATERIALIZED = "project_info_materialized"
    KNOWLEDGE_MATERIALIZED = "knowledge_materialized"
    KNOWLEDGE_FAIL = "knowledge_fail"


SKILL_MATERIALIZE_FAILED = "SKILL_MATERIALIZE_FAILED"
_OBS_UPLOAD_RETRIES_DEFAULT = 2
_OBS_UPLOAD_RETRIES_MAX = 4
_OBS_URL_CANDIDATES_MAX = 3
_OBS_RETRY_BASE_S_DEFAULT = 0.2
_OBS_RETRY_MAX_S_DEFAULT = 2.0
# 来源（B2）：复用 `_agentsphere_common._UPLOAD_SKILL_TIMEOUT_S=120` 作为整段重试总预算。
_OBS_RETRY_TOTAL_BUDGET_S_DEFAULT = 120.0


class SkillMaterializeError(Exception):

    def __init__(self, message: str = "", error_code: str = SKILL_MATERIALIZE_FAILED):
        super().__init__(message)
        self.error_code = error_code or SKILL_MATERIALIZE_FAILED


class SkillMaterializer:

    def __init__(self, sink, env: dict, progress=None, log_tag: str = ""):
        self._sink = sink
        self._env = env
        self._progress_cb = progress
        self._log_tag = log_tag
        # 落盘裁决结果缓存（Issue #7035）：写入端与 {{SKILL_DIR}} 替换端必须同值，
        # 且一次任务内只探测一次 git。
        self._skill_dir = None
        self._task_scope = ""
        self._task_owner = ""
        self._prompt_skill_name = ""
        self._active_subdirs: dict = {}

    def _config_value(self, name: str, default: str = "") -> str:
        raw = self._env.get(name)
        if raw is None or str(raw).strip() == "":
            raw = os.environ.get(name, "")
        value = str(raw).strip() if raw is not None else ""
        return value or default

    def _config_int(self, name: str, default: int, low: int, high: int) -> int:
        raw = self._config_value(name)
        if not raw:
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return default
        return max(low, min(high, value))

    def _config_float(self, name: str, default: float) -> float:
        raw = self._config_value(name)
        if not raw:
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) and value > 0 else default

    def _obs_url_candidates(self, primary: str) -> list:
        candidates = []
        seen = set()

        def _add(value):
            item = str(value or "").strip()
            if item and item not in seen and len(candidates) < _OBS_URL_CANDIDATES_MAX:
                seen.add(item)
                candidates.append(item)

        if not is_allowed_primary_obs_url(primary):
            log.warning(
                f"{self._log_tag}skip OBS primary url with disallowed scheme: "
                f"{obs_url_display(primary)}")
            return candidates
        _add(primary)
        raw = self._config_value("SKILL_OBS_URL_CANDIDATES")
        for item in re.split(r"[,;\n\r]+", raw):
            item = item.strip()
            if not item:
                continue
            if not is_allowed_obs_candidate(item, primary):
                log.warning(
                    f"{self._log_tag}skip disallowed OBS candidate url: "
                    f"{obs_url_display(item)}")
                continue
            _add(item)
        return candidates

    def _obs_upload_retries(self) -> int:
        return self._config_int(
            "SKILL_OBS_UPLOAD_RETRIES", _OBS_UPLOAD_RETRIES_DEFAULT,
            0, _OBS_UPLOAD_RETRIES_MAX)

    def _obs_retry_delay(self, attempt: int) -> float:
        base = self._config_float(
            "SKILL_OBS_UPLOAD_RETRY_BASE_S", _OBS_RETRY_BASE_S_DEFAULT)
        cap = self._config_float(
            "SKILL_OBS_UPLOAD_RETRY_MAX_S", _OBS_RETRY_MAX_S_DEFAULT)
        return min(base * (2 ** max(0, attempt - 1)), cap)

    def _obs_total_budget(self) -> float:
        return self._config_float(
            "SKILL_OBS_UPLOAD_TOTAL_TIMEOUT_S", _OBS_RETRY_TOTAL_BUDGET_S_DEFAULT)

    async def _upload_skill_obs(self, primary: str) -> str:
        candidates = self._obs_url_candidates(primary)
        if not candidates:
            raise RuntimeError("OBS upload URL rejected: disallowed scheme or origin")
        retries = self._obs_upload_retries()
        deadline = time.monotonic() + self._obs_total_budget()
        failures = []
        for index, url in enumerate(candidates):
            if failures and time.monotonic() >= deadline:
                break
            for attempt in range(retries + 1):
                if failures and time.monotonic() >= deadline:
                    break
                try:
                    await asyncio.to_thread(self._sink.upload_skill, url)
                    return url
                except Exception as e:
                    detail = sanitize_obs_error_text(str(e), url)
                    failures.append(
                        f"candidate={index + 1} url={obs_url_display(url)} err={detail}")
                    log.warning(
                        f"{self._log_tag}skill OBS upload attempt failed: "
                        f"candidate={index + 1} attempt={attempt + 1} "
                        f"url={obs_url_display(url)} err={detail}")
                    if not is_retryable_obs_upload_error(e):
                        log.warning(
                            f"{self._log_tag}skill OBS upload error is not retryable, "
                            f"switching candidate: candidate={index + 1}")
                        break
                    if attempt < retries:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        await asyncio.sleep(
                            min(self._obs_retry_delay(attempt + 1), remaining))
        if failures:
            raise RuntimeError("; ".join(failures))
        raise RuntimeError("OBS upload attempts exhausted")

    async def _progress(self, stage: str, detail: str = "") -> None:
        if not self._progress_cb:
            return
        try:
            await self._progress_cb(stage, detail)
        except Exception:
            pass

    @staticmethod
    def _resolve_task_tier(task: dict) -> tuple:
        _cached = (task or {}).get("_skill_tier")
        if isinstance(_cached, dict) and "scope" in _cached:
            return str(_cached.get("scope") or ""), str(_cached.get("owner_id") or "")
        _scope = str(task.get("skill_scope") or task.get("scope") or "")
        _owner = str(task.get("skill_owner") or task.get("owner_id") or "")
        _sid = int(task.get("skill_id") or 0)
        if _sid:
            _row = resolve_skill_tier(_sid)
            _scope = str(_row.get("scope") or _scope)
            _owner = str(_row.get("owner_id") or _owner)
        task["_skill_tier"] = {
            "scope": _scope, "owner_id": _owner,
            "skill_path": str(task.get("skill_path") or ""),
        }
        return _scope, _owner

    def _subdir_for(self, skill_name: str, scope: str | None = None,
                    owner: str | None = None) -> str:
        _safe = _normalize_rel_path(skill_name)
        _cached = self._active_subdirs.get(_safe)
        if _cached:
            return _cached
        _scope = self._task_scope if scope is None else scope
        _owner = self._task_owner if owner is None else owner
        if not _scope:
            return _safe
        return os.path.basename(resolve_materialized_dir(
            self._skill_target_dir(), _safe, _scope, _owner, for_write=True))

    def _settle_uploaded_subdir(self, skill_name: str) -> str:
        _safe = _normalize_rel_path(skill_name)
        _desired = self._subdir_for(_safe)
        if _desired == _safe:
            return _safe
        if not callable(getattr(self._sink, "read_file", None)):
            self._active_subdirs[_safe] = _safe
            return _safe
        for _cand in (_desired, _safe):
            _path = os.path.join(self._skill_target_dir(), _cand, SKILL_MD_FILENAME)
            try:
                _text = self._sink.read_file(_path)
            except Exception as e:
                log.warning(f"{self._log_tag}read back candidate {_path} for "
                            f"skill '{skill_name}' failed: {e}")
                continue
            if _text is not None and skill_entry_text_readable(_text):
                self._active_subdirs[_safe] = _cand
                return _cand
        return _desired

    async def materialize(self, task: dict, prompt: str) -> str:
        _skill_obs_url = self._env.get("SKILL_OBS_URL", "")
        _skill_name = str(task.get("skill") or "").strip()
        self._task_scope, self._task_owner = self._resolve_task_tier(task)
        self._prompt_skill_name = _skill_name
        self._active_subdirs = {}
        _skill_id = int(task.get("skill_id") or 0)
        _skills, _ref_keys = self._split_skill_files(task.get("skill_files", ""))
        # 落盘裁决含只读 git 子进程，入口无条件在线程池预热并缓存（Issue #7035）：
        # 后续写入端、降级分支与 {{SKILL_DIR}} 替换端只读缓存；即使仅 OBS 引用或
        # prompt 无占位符，也不在事件循环内同步触发 git 探测。
        await asyncio.to_thread(self._skill_target_dir)
        _version = self._first_version(_skills, _skill_name)

        if not _skill_obs_url and not _skills:
            if _ref_keys:
                return await self._degrade(
                    task, prompt, self._reference_only_reason(_ref_keys), list(_ref_keys),
                    skill_id=_skill_id, version=_version)
            if _skill_name:
                log.warning(f"{self._log_tag}skill '{_skill_name}' bound without any "
                            f"materializable source (no SKILL_OBS_URL, no skill_files)")
                await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL,
                                     f"skill={_skill_name} no source delivered")
            return self._replace_skill_dir(prompt)

        _materialized = False
        _empty_names: set = set()
        _degrade_reason = ""

        _obs_error = ""
        if _skill_obs_url:
            try:
                _uploaded_url = await self._upload_skill_obs(_skill_obs_url)
                for _ename in self._skill_names(task, _skills, _ref_keys):
                    try:
                        await asyncio.to_thread(self._settle_uploaded_subdir, _ename)
                    except ValueError as e:
                        log.warning(f"{self._log_tag}skip settling skill '{_ename}': {e}")
                        continue
                _unreadable = await asyncio.to_thread(
                    self._unreadable_entries,
                    self._skill_names(task, _skills, _ref_keys))
                if _unreadable:
                    _empty_names.update(_unreadable)
                    _degrade_reason = self._empty_entry_reason("OBS upload", _unreadable)
                    log.warning(f"{self._log_tag}{_degrade_reason}")
                    await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL,
                                         _degrade_reason)
                else:
                    _shown = obs_url_display(_uploaded_url)[:60]
                    log.info(f"{self._log_tag}skill uploaded: url={_shown}")
                    await self._progress(MaterializeStage.SKILL_UPLOADED, f"url={_shown}")
                    _materialized = True
            except Exception as e:
                _obs_error = sanitize_obs_error_text(str(e), _skill_obs_url)
                log.warning(f"{self._log_tag}skill OBS upload failed, "
                            f"fallback to skill_files: {_obs_error}")
                await self._progress(MaterializeStage.SKILL_UPLOAD_FAIL,
                                     f"err={_obs_error}")

        _written: dict = {}
        _missing_refs: dict = {}
        if not _materialized and _skills:
            _incomplete, _empty_inline = self._incomplete_skill_files(_skills)
            if _incomplete:
                _reason = format_skill_materialize_failure(
                    _skill_name, self._missing_entry_names(_skills),
                    f"skill_files incomplete: {'; '.join(_incomplete)}",
                    skill_id=_skill_id, version=_version)
                if _obs_error:
                    _reason = (f"skill materialize failed: OBS upload failed: "
                               f"{_obs_error} + {_reason}")
                log.warning(f"{self._log_tag}{_reason}")
                await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL, _reason)
                raise SkillMaterializeError(_reason)
            for _name in _empty_inline:
                _skills.pop(_name, None)
            if _empty_inline:
                _empty_names.update(_empty_inline)
                _degrade_reason = self._empty_entry_reason("inline payload", _empty_inline)
                log.warning(f"{self._log_tag}{_degrade_reason}")
                await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL,
                                     _degrade_reason)
            _written, _failures = await self._write_skill_files(_skills)
            _missing_md = sorted(n for n, rels in _written.items()
                                 if SKILL_MD_FILENAME not in rels)
            _absent = sorted(set(_skills) - set(_written))
            _missing_refs = self._missing_references(_skills, _written)
            if not _failures and not _missing_md and not _missing_refs:
                _unreadable = await asyncio.to_thread(
                    self._unreadable_entries, list(_written))
                if _unreadable:
                    _degrade_reason = self._empty_entry_reason("write", _unreadable)
                    for _name in _unreadable:
                        _written.pop(_name, None)
                    _empty_names.update(_unreadable)
                    log.warning(f"{self._log_tag}{_degrade_reason}")
                _resolved_empty = bool(_empty_names)
                _empty_names.difference_update(_written)
                if not _empty_names:
                    _count = sum(len(rels) for rels in _written.values())
                    log.info(f"{self._log_tag}skill_files materialized: files={_count}")
                    await self._progress(MaterializeStage.SKILL_MATERIALIZED, f"files={_count}")
                    if _resolved_empty:
                        task["_skill_materialize"] = {
                            "status": "recovered",
                            "detail": (f"empty {SKILL_MD_FILENAME} recovered by "
                                       f"inline skill_files"),
                            "skill_dir": self._skill_target_dir(),
                            "skill_id": int(task.get("skill_id") or 0),
                        }
                    _materialized = True
            else:
                _missing_list = sorted(set(_absent) | set(_missing_md))
                for _refs in _missing_refs.values():
                    for _ref in _refs:
                        if _ref not in _missing_list:
                            _missing_list.append(_ref)
                _degrade_reason = format_skill_materialize_failure(
                    _skill_name, _missing_list,
                    self._incomplete_reason(_failures, _missing_md, _absent, _missing_refs),
                    skill_id=_skill_id, version=_version)
                log.warning(f"{self._log_tag}skill_files materialize incomplete: {_degrade_reason}")

        if not _materialized:
            if _empty_names:
                _recovered = await self._repull_registered_skill(task)
                if _recovered:
                    return self._replace_skill_dir(prompt)
            if _skill_obs_url and not _empty_names:
                await self._progress(MaterializeStage.SKILL_FAIL,
                                     "OBS + skill_files both failed")
                _obs_reason = (f"OBS upload failed: {_obs_error}"
                               if _obs_error else "OBS upload failed")
                _extra = _degrade_reason or ("no inline skill_files" if not _skills else "")
                _reason = f"skill materialize failed: {_obs_reason}"
                if _extra:
                    _reason += f" + {_extra}"
                raise SkillMaterializeError(_reason)
            _degrade_names = list(dict.fromkeys([*_skills, *sorted(_empty_names)]))
            return await self._degrade(task, prompt, _degrade_reason, _degrade_names,
                                       _written, _missing_refs,
                                       skill_id=_skill_id, version=_version)

        # 物化后自检（Issue #7035）：落盘目录在 git 工作树内时，`git status --porcelain`
        # 不应因本次物化新增改动；非空只清理本次写入清单内的未跟踪产物并记 WARNING，不阻断任务。
        # 远端通道（沙箱 probe）与无 probe 的远端不可见路径都在自检内显式记录跳过原因。
        await asyncio.to_thread(
            verify_materialized_dir, self._skill_target_dir(),
            repo_dir=self._repo_dir(), log_tag=self._log_tag,
            probe=self._probe(), written=self._written_manifest(_written))

        return self._replace_skill_dir(prompt)

    def _skill_names(self, task: dict, skills: dict, ref_keys: dict) -> list:
        _bound = str(task.get("skill") or "").strip()
        _names = ([_bound] if _bound else []) + list(skills) + list(ref_keys)
        return list(dict.fromkeys(n for n in _names if n))

    @staticmethod
    def _empty_entry_reason(stage: str, names: list) -> str:
        return (f"empty or unreadable {SKILL_MD_FILENAME} after {stage} "
                f"for: {', '.join(names)}")

    def _entry_readable(self, skill_name: str) -> bool:
        _read = getattr(self._sink, "read_file", None)
        if not callable(_read):
            log.warning(f"{self._log_tag}sink lacks read_file; cannot verify "
                        f"{skill_name}/{SKILL_MD_FILENAME}")
            return False
        try:
            _subdir = self._subdir_for(skill_name)
        except ValueError:
            return False
        _path = os.path.join(self._skill_target_dir(), _subdir, SKILL_MD_FILENAME)
        try:
            _text = _read(_path)
        except Exception as e:
            log.warning(f"{self._log_tag}read back {_path} failed: {e}")
            return False
        if _text is None:
            log.warning(f"{self._log_tag}read back {_path} returned no content")
            return False
        return skill_entry_text_readable(_text)

    def _unreadable_entries(self, names: list) -> list:
        return [_name for _name in names if not self._entry_readable(_name)]

    def _registry_repull_evidence(self, task: dict) -> tuple:
        _skill_id = int(task.get("skill_id") or 0)
        _scope = str(task.get("skill_scope") or task.get("scope") or "")
        _owner = str(task.get("skill_owner") or task.get("owner_id") or "")
        _obs_key = ""
        try:
            _parsed = json.loads(task.get("skill_files") or "{}")
        except Exception:
            _parsed = {}
        if isinstance(_parsed, dict):
            for _files in _parsed.values():
                try:
                    _body, _key = split_obs_reference(_files)
                except Exception:
                    _key = ""
                if _key:
                    _obs_key = _key
                    break
        _zip_key = _obs_key
        _source_dir = ""
        _task_path = str(task.get("skill_path") or "")
        if _task_path:
            if os.path.isfile(_task_path):
                _task_path = os.path.dirname(_task_path)
            if os.path.isdir(_task_path):
                _source_dir = _task_path
        if _skill_id:
            try:
                from src.domains.mgmt.public import get_skill_by_id, get_skill_path
                _sk = get_skill_by_id(_skill_id) or {}
                if _sk:
                    _scope = str(_sk.get("scope") or _scope)
                    _owner = str(_sk.get("owner_id") or _owner)
                    _key = str(_sk.get("file_path") or "")
                    if _key:
                        _zip_key = _key
                    _path = get_skill_path(_skill_id)
                    if _path and os.path.isfile(_path):
                        _source_dir = _source_dir or os.path.dirname(_path)
            except Exception as e:
                log.warning(f"{self._log_tag}skill registry evidence resolve failed: {e}")
        _fetch_zip = None
        if _zip_key:
            from src.domains.runtime.storage import get_skill_zip_bytes
            _fetch_zip = lambda: get_skill_zip_bytes(_zip_key)
        return _skill_id, _scope, _owner, _fetch_zip, _source_dir

    async def _repull_registered_skill(self, task: dict) -> bool:
        _name = str(task.get("skill") or "").strip()
        if not _name:
            return False
        try:
            _sid, _scope, _owner, _fetch_zip, _source_dir = \
                self._registry_repull_evidence(task)
        except Exception as e:
            log.warning(f"{self._log_tag}skill re-pull evidence resolve failed: {e}")
            return False
        if not (_sid or _scope or _fetch_zip or _source_dir):
            log.warning(f"{self._log_tag}skill re-pull skipped: no registry source for '{_name}'")
            return False
        _skill_dir = self._skill_target_dir()
        try:
            _dst_subdir = self._subdir_for(_name, _scope, _owner)
        except ValueError:
            return False
        with tempfile.TemporaryDirectory(prefix="grape-skill-repull-") as _tmp:
            _out = await asyncio.to_thread(
                repull_registered_skill, _tmp, _name,
                skill_id=_sid, scope=_scope, owner_id=_owner,
                fetch_zip=_fetch_zip, source_dir=_source_dir,
                stage="cloud_sandbox")
            if _out.get("status") != "ok":
                log.warning(f"{self._log_tag}skill re-pull failed for '{_name}': "
                            f"status={_out.get('status')} detail={(_out.get('detail') or '-')[:200]}")
                return False
            _root = (_out.get("skill_dir")
                     or resolve_materialized_dir(_tmp, _name, _scope, _owner,
                                                 for_write=True))
            _entries = []
            for _dirpath, _dirnames, _filenames in os.walk(_root):
                _dirnames.sort()
                for _fn in sorted(_filenames):
                    _full = os.path.join(_dirpath, _fn)
                    _rel = os.path.relpath(_full, _root).replace(os.sep, "/")
                    try:
                        with open(_full, "rb") as _fh:
                            _raw = _fh.read()
                    except Exception as e:
                        log.warning(f"{self._log_tag}skill re-pull read failed: {_rel}: {e}")
                        return False
                    if is_skill_text_file(_rel, _raw):
                        _entries.append((_rel, strip_utf8_bom_text(_raw.decode("utf-8"))))
                    else:
                        _entries.append((_rel, _raw))
            if not _entries:
                log.warning(f"{self._log_tag}skill re-pull produced no files for '{_name}'")
                return False
            for _rel, _content in _entries:
                await asyncio.to_thread(
                    self._sink.write_file, _skill_dir, f"{_dst_subdir}/{_rel}", _content)
            self._active_subdirs[_normalize_rel_path(_name)] = _dst_subdir
        _unreadable = await asyncio.to_thread(self._unreadable_entries, [_name])
        if _unreadable:
            log.warning(f"{self._log_tag}{self._empty_entry_reason('re-pull', _unreadable)}")
            return False
        task["_skill_materialize"] = {
            "status": "recovered",
            "detail": f"empty SKILL.md recovered by re-pull from {_out.get('source') or 'registry'}",
            "skill_dir": _skill_dir,
            "skill_id": _sid,
        }
        await self._progress(MaterializeStage.SKILL_MATERIALIZED,
                             "recovered by re-pull")
        log.info(f"{self._log_tag}skill entry empty, recovered by re-pull "
                 f"source={_out.get('source') or 'registry'}")
        return True

    def _split_skill_files(self, raw) -> tuple[dict, dict]:
        if not raw:
            return {}, {}
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            log.warning(f"{self._log_tag}skill_files payload unparseable, "
                        f"treated as no skill_files: {e}")
            return {}, {}
        if not isinstance(parsed, dict):
            return {}, {}
        _content: dict[str, dict] = {}
        _refs: dict[str, str] = {}
        for _name, _files in parsed.items():
            _body, _key = split_obs_reference(_files)
            _body = {rel: body for rel, body in _body.items() if body is not None}
            if _body:
                _content[str(_name)] = _body
            if _key:
                _refs[str(_name)] = _key
        return _content, _refs

    async def _write_skill_files(self, skills: dict) -> tuple[dict, list]:
        _skill_dir = self._skill_target_dir()
        _written: dict[str, list] = {}
        _failures: list[str] = []
        for _name, files in skills.items():
            try:
                _safe_name = _normalize_rel_path(_name)
                _subdir = self._subdir_for(_safe_name)
            except ValueError as e:
                _failures.append(str(e))
                continue
            _body: list[tuple[str, str]] = []
            _entry = ""
            for rel, content in files.items():
                _text = content if isinstance(content, str) else str(content)
                if _is_entry_rel(rel):
                    _entry = _text
                    continue
                _body.append((rel, _text))
            _landed, _skill_failed = await self._write_entries(_skill_dir, _subdir, _body)
            _written.setdefault(_safe_name, []).extend(_landed)
            _failures.extend(_skill_failed)
            if _entry:
                try:
                    await self._write_entry(_skill_dir, _subdir, SKILL_MD_FILENAME, _entry)
                    _written[_safe_name].append(SKILL_MD_FILENAME)
                except Exception as e:
                    _failures.append(f"{_name}/{SKILL_MD_FILENAME}: {e}")
        return {n: rels for n, rels in _written.items() if rels}, _failures

    async def _write_entries(self, skill_dir: str, subdir: str,
                             entries: list) -> tuple[list, list]:
        _landed: list = []
        _failures: list = []
        for rel, content in entries:
            try:
                await self._write_entry(skill_dir, subdir, rel, content)
                _landed.append(_normalize_rel_path(rel))
            except Exception as e:
                _failures.append(f"{subdir}/{rel}: {e}")
        return _landed, _failures

    async def _write_entry(self, skill_dir: str, subdir: str, rel: str,
                           content: str) -> None:
        _safe_rel = _normalize_rel_path(rel)
        _text = strip_utf8_bom_text(content if isinstance(content, str) else str(content))
        await asyncio.to_thread(
            self._sink.write_file, skill_dir, f"{subdir}/{_safe_rel}", _text)

    @staticmethod
    def _missing_references(skills: dict, written: dict) -> dict:
        _missing: dict = {}
        for _name, files in skills.items():
            try:
                _safe_name = _normalize_rel_path(_name)
            except ValueError:
                continue
            _entry = ""
            for rel, content in files.items():
                if _is_entry_rel(rel):
                    _entry = content if isinstance(content, str) else str(content)
                    break
            if not _entry:
                continue
            _landed = set(written.get(_safe_name) or [])
            _declared = parse_skill_md_references_text(_entry, _safe_name)
            _absent = [ref for ref in _declared if ref not in _landed]
            if _absent:
                _missing[_safe_name] = _absent
        return _missing

    @staticmethod
    def _skill_version(files: dict) -> str:
        for rel, content in (files or {}).items():
            if _is_entry_rel(rel):
                return read_skill_version_text(content if isinstance(content, str) else "")
        return ""

    @classmethod
    def _first_version(cls, skills: dict, bound: str = "") -> str:
        names = ([bound] if bound in skills else []) + [n for n in skills if n != bound]
        for name in names:
            version = cls._skill_version(skills.get(name) or {})
            if version:
                return version
        return ""

    @staticmethod
    def _missing_entry_names(skills: dict) -> list:
        missing = []
        for _name, files in skills.items():
            _ok, _absent = validate_skill_files(files, _name)
            if not _ok:
                for item in _absent:
                    if item not in missing:
                        missing.append(item)
        return missing

    @staticmethod
    def _incomplete_skill_files(skills: dict) -> tuple:
        _bad: list = []
        _empty: list = []
        for _name, files in skills.items():
            if classify_skill_entry(files) == "empty":
                _empty.append(_name)
                continue
            _ok, _missing = validate_skill_files(files, _name)
            if not _ok:
                _bad.append(f"{_name} missing {', '.join(_missing[:10])}")
        return _bad, _empty

    @staticmethod
    def _reference_only_reason(ref_keys: dict) -> str:
        return "; ".join(
            f"skill '{name}' delivered as OBS reference ({key}) without a signed "
            f"download URL; content not materialized"
            for name, key in ref_keys.items())

    @staticmethod
    def _incomplete_reason(failures: list, missing_md: list, absent: list,
                           missing_refs: dict | None = None) -> str:
        _parts = []
        if absent:
            _parts.append(f"no file landed for: {', '.join(absent)}")
        if missing_md:
            _parts.append(f"SKILL.md missing for: {', '.join(missing_md)}")
        for _name, _refs in (missing_refs or {}).items():
            _parts.append(f"references declared in SKILL.md not landed for {_name}: "
                          f"{', '.join(_refs[:5])}")
        if failures:
            _parts.append(f"write failed: {'; '.join(failures[:5])}")
        return "; ".join(_parts) or "skill_files materialize produced 0 files"

    async def _degrade(self, task: dict, prompt: str, reason: str,
                       skill_names: list, written: dict | None = None,
                       missing_refs: dict | None = None,
                       *, skill_id: int = 0, version: str = "") -> str:
        _skill_dir = self._skill_target_dir()
        _bound = str(task.get("skill") or "").strip()
        _settled = {n for n, rels in (written or {}).items() if SKILL_MD_FILENAME in rels}
        await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL, reason)
        _marked: list = []
        _missing = sorted({rel for refs in (missing_refs or {}).values() for rel in refs})
        for _name in dict.fromkeys([n for n in [*skill_names, _bound] if n]):
            try:
                _safe_name = _normalize_rel_path(_name)
                _subdir = self._subdir_for(_safe_name)
            except ValueError:
                continue
            if _safe_name in _settled:
                continue
            try:
                await asyncio.to_thread(
                    self._sink.write_file, _skill_dir,
                    f"{_subdir}/{FALLBACK_FILENAME}",
                    skill_fallback_notice_text(
                        _name, reason, "sandbox_materialize", _skill_dir,
                        skill_id=skill_id, version=version, missing=_missing,
                        dst=os.path.join(_skill_dir, _subdir)))
                _marked.append(_safe_name)
            except Exception as e:
                log.warning(f"{self._log_tag}fallback notice write failed for {_name}: {e}")
        task["_skill_materialize"] = {"status": "degraded", "detail": reason,
                                      "skill_dir": _skill_dir,
                                      "skill_id": int(skill_id or task.get("skill_id") or 0),
                                      "version": version, "missing": _missing}
        _notice_dst = ""
        _notice_name = _bound or (_marked[0] if _marked else "")
        if _notice_name:
            try:
                _notice_dst = os.path.join(
                    _skill_dir, self._subdir_for(_notice_name))
            except ValueError:
                _notice_dst = ""
        return self._replace_skill_dir(prompt) + self._degrade_notice(
            _skill_dir, reason, _marked, _settled, set((missing_refs or {})),
            skill_name=_bound, skill_id=skill_id, version=version,
            dst=_notice_dst)

    @staticmethod
    def _degrade_notice(skill_dir: str, reason: str, fallback_written: list,
                        entry_landed: set, refs_missing: set,
                        skill_name: str = "", *, skill_id: int = 0,
                        version: str = "", dst: str = "") -> str:
        _states = []
        if fallback_written:
            _states.append(
                f"No usable skill content landed for: {', '.join(fallback_written)}; "
                f"{FALLBACK_FILENAME} under those skill directories carries the reason.")
        _partial = sorted(entry_landed & refs_missing)
        if _partial:
            _states.append(
                f"{SKILL_MD_FILENAME} landed for: {', '.join(_partial)}, but the references "
                f"it declares are missing; do not follow the references in it.")
        _entry_only = sorted(entry_landed - set(_partial))
        if _entry_only:
            _states.append(
                f"{SKILL_MD_FILENAME} landed for: {', '.join(_entry_only)}, but the package "
                f"is incomplete; some files failed to materialize.")
        if not _states:
            _states.append("No skill content was written to the skill directory.")
        _ids = []
        if int(skill_id or 0):
            _ids.append(f"skill_id={int(skill_id)}")
        if version:
            _ids.append(f"version={version}")
        _id_text = (" " + " ".join(_ids)) if _ids else ""
        _name = (skill_name or (fallback_written[0] if fallback_written else "")
                 or "<skill>")
        _guidance = ""
        if int(skill_id or 0):
            _guidance = (f"Read the bound skill directly by id "
                         f"(`grape skills detail --skill_id {int(skill_id)} --json-out`) "
                         f"or resolve it by name (`grape skills search --q <skill> --json-out`) "
                         f"before proceeding. ")
        _hint = ""
        if dst:
            _hint = skill_recovery_hint_text(_name, skill_dir, dst=dst)
        else:
            try:
                _dst = os.path.join(skill_dir, _normalize_rel_path(_name))
            except ValueError:
                _dst = ""
            if _dst:
                _hint = skill_recovery_hint_text(_name, skill_dir, dst=_dst)
        return (f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir}"
                f"{_id_text} (degraded): {reason}. {' '.join(_states)} {_guidance}"
                f"{_hint}")

    def _skill_target_dir(self) -> str:
        if self._skill_dir is None:
            self._skill_dir = resolve_skill_dir(
                self._raw_skill_target_dir(), repo_dir=self._repo_dir(),
                log_tag=self._log_tag, probe=self._probe(), register=self._register())
        return self._skill_dir

    def _raw_skill_target_dir(self) -> str:
        from .asset_paths import SKILLS_DIR
        _skill_dir = getattr(self._sink, "skill_dir", "") or ""
        if _skill_dir:
            return _skill_dir
        _asset_dir = getattr(self._sink, "asset_dir", "") or ""
        if _asset_dir:
            return f"{_asset_dir}/skills"
        _repo_dir = getattr(self._sink, "repo_dir", "") or ""
        if _repo_dir:
            return f"{_repo_dir}/.skills"
        return SKILLS_DIR

    def _repo_dir(self) -> str:
        return getattr(self._sink, "repo_dir", "") or ""

    def _probe(self):
        """git 探测通道——远端 sink 提供 ``git_probe`` 时走沙箱内 git。

        远端 sink 的 ``git_probe`` 为 None（沙箱无 ``run_cmd``）时返回 None，
        表示该通道不可探测：裁决与自检显式记「跳过（远端不可见）」，不得回落
        本机 probe 去查远端路径。本机 sink 无 ``git_probe`` 属性时用本机探测。
        """
        if hasattr(self._sink, "git_probe"):
            return getattr(self._sink, "git_probe", None) or None
        return _DEFAULT_PROBE

    @staticmethod
    def _written_manifest(written: dict) -> list:
        """本次写入清单（相对 skill_dir 的路径）——自检清理只认这些产物。"""
        return [f"{name}/{rel}" for name, rels in (written or {}).items()
                for rel in (rels or [])]

    def _register(self):
        """`info/exclude` 登记通道——远端 sink 无等价能力时返回 None（由自检兜底）。"""
        fn = getattr(self._sink, "exclude_register", None)
        if callable(fn):
            return fn
        if getattr(self._sink, "git_probe", None) is not None:
            return None
        from .skill_dir_guard import local_exclude_register
        return local_exclude_register

    def _replace_skill_dir(self, prompt: str) -> str:
        _skill_dir = self._skill_target_dir()
        out = prompt.replace("{{SKILL_DIR}}", _skill_dir)
        _name = (self._prompt_skill_name or "").strip()
        if not _name:
            return out
        try:
            _subdir = self._subdir_for(_name)
        except ValueError:
            return out
        if not _subdir or _subdir == _name:
            return out
        out = rewrite_prompt_skill_layout(out, _name, _subdir)
        _name_dir = os.path.join(_skill_dir, _name)
        _sub_dir = os.path.join(_skill_dir, _subdir)

        def _repl(m):
            if (m.group(2) or "") != _name_dir:
                return m.group(0)
            return f"{m.group(1)}{_sub_dir}/SKILL.md"
        return _SKILL_FILE_LINE_RE.sub(_repl, out)
