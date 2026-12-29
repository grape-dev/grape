
import json
import asyncio
import logging

from src.domains.runtime.engine.skill_materialize import (
    FALLBACK_FILENAME,
    SKILL_MD_FILENAME,
    _normalize_rel_path,
    parse_skill_md_references_text,
    skill_fallback_notice_text,
    skill_recovery_hint_text,
    split_obs_reference,
    validate_skill_files,
)
from .skill_dir_guard import _DEFAULT_PROBE, resolve_skill_dir, verify_materialized_dir

log = logging.getLogger(__name__)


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


class SkillMaterializeError(Exception):
    pass


class SkillMaterializer:

    def __init__(self, sink, env: dict, progress=None, log_tag: str = ""):
        self._sink = sink
        self._env = env
        self._progress_cb = progress
        self._log_tag = log_tag
        # 落盘裁决结果缓存（Issue #7035）：写入端与 {{SKILL_DIR}} 替换端必须同值，
        # 且一次任务内只探测一次 git。
        self._skill_dir = None

    async def _progress(self, stage: str, detail: str = "") -> None:
        if not self._progress_cb:
            return
        try:
            await self._progress_cb(stage, detail)
        except Exception:
            pass

    async def materialize(self, task: dict, prompt: str) -> str:
        _skill_obs_url = self._env.get("SKILL_OBS_URL", "")
        _skill_name = str(task.get("skill") or "").strip()
        _skills, _ref_keys = self._split_skill_files(task.get("skill_files", ""))
        # 落盘裁决含只读 git 子进程，入口无条件在线程池预热并缓存（Issue #7035）：
        # 后续写入端、降级分支与 {{SKILL_DIR}} 替换端只读缓存；即使仅 OBS 引用或
        # prompt 无占位符，也不在事件循环内同步触发 git 探测。
        await asyncio.to_thread(self._skill_target_dir)

        if not _skill_obs_url and not _skills:
            if _ref_keys:
                return await self._degrade(
                    task, prompt, self._reference_only_reason(_ref_keys), list(_ref_keys))
            if _skill_name:
                log.warning(f"{self._log_tag}skill '{_skill_name}' bound without any "
                            f"materializable source (no SKILL_OBS_URL, no skill_files)")
                await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL,
                                     f"skill={_skill_name} no source delivered")
            return self._replace_skill_dir(prompt)

        _materialized = False

        if _skill_obs_url:
            try:
                await asyncio.to_thread(self._sink.upload_skill, _skill_obs_url)
                log.info(f"{self._log_tag}skill uploaded: url={_skill_obs_url[:60]}")
                await self._progress(MaterializeStage.SKILL_UPLOADED, f"url={_skill_obs_url[:60]}")
                _materialized = True
            except Exception as e:
                log.warning(f"{self._log_tag}skill OBS upload failed, fallback to skill_files: {e}")
                await self._progress(MaterializeStage.SKILL_UPLOAD_FAIL, f"err={e}")

        _degrade_reason = ""
        _written: dict = {}
        _missing_refs: dict = {}
        if not _materialized and _skills:
            _incomplete = self._incomplete_skill_files(_skills)
            if _incomplete:
                _reason = f"skill_files incomplete: {'; '.join(_incomplete)}"
                log.warning(f"{self._log_tag}{_reason}")
                await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL, _reason)
                raise SkillMaterializeError(_reason)
            _written, _failures = await self._write_skill_files(_skills)
            _missing_md = sorted(n for n, rels in _written.items()
                                 if SKILL_MD_FILENAME not in rels)
            _absent = sorted(set(_skills) - set(_written))
            _missing_refs = self._missing_references(_skills, _written)
            if not _failures and not _missing_md and not _missing_refs:
                _count = sum(len(rels) for rels in _written.values())
                log.info(f"{self._log_tag}skill_files materialized: files={_count}")
                await self._progress(MaterializeStage.SKILL_MATERIALIZED, f"files={_count}")
                _materialized = True
            else:
                _degrade_reason = self._incomplete_reason(
                    _failures, _missing_md, _absent, _missing_refs)
                log.warning(f"{self._log_tag}skill_files materialize incomplete: {_degrade_reason}")

        if not _materialized:
            if _skill_obs_url:
                await self._progress(MaterializeStage.SKILL_FAIL, "OBS + skill_files both failed")
                raise SkillMaterializeError(
                    f"skill materialize failed: OBS upload failed + "
                    f"{_degrade_reason or 'no inline skill_files'}"
                )
            return await self._degrade(task, prompt, _degrade_reason, list(_skills),
                                       _written, _missing_refs)

        # 物化后自检（Issue #7035）：落盘目录在 git 工作树内时，`git status --porcelain`
        # 不应因本次物化新增改动；非空只清理本次写入清单内的未跟踪产物并记 WARNING，不阻断任务。
        # 远端通道（沙箱 probe）与无 probe 的远端不可见路径都在自检内显式记录跳过原因。
        await asyncio.to_thread(
            verify_materialized_dir, self._skill_target_dir(),
            repo_dir=self._repo_dir(), log_tag=self._log_tag,
            probe=self._probe(), written=self._written_manifest(_written))

        return self._replace_skill_dir(prompt)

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
            _landed, _skill_failed = await self._write_entries(_skill_dir, _safe_name, _body)
            _written.setdefault(_safe_name, []).extend(_landed)
            _failures.extend(_skill_failed)
            if _entry and not _skill_failed:
                try:
                    await self._write_entry(_skill_dir, _safe_name, SKILL_MD_FILENAME, _entry)
                    _written[_safe_name].append(SKILL_MD_FILENAME)
                except Exception as e:
                    _failures.append(f"{_name}/{SKILL_MD_FILENAME}: {e}")
        return {n: rels for n, rels in _written.items() if rels}, _failures

    async def _write_entries(self, skill_dir: str, safe_name: str,
                             entries: list) -> tuple[list, list]:
        _landed: list = []
        _failures: list = []
        for rel, content in entries:
            try:
                await self._write_entry(skill_dir, safe_name, rel, content)
                _landed.append(_normalize_rel_path(rel))
            except Exception as e:
                _failures.append(f"{safe_name}/{rel}: {e}")
        return _landed, _failures

    async def _write_entry(self, skill_dir: str, safe_name: str, rel: str,
                           content: str) -> None:
        _safe_rel = _normalize_rel_path(rel)
        await asyncio.to_thread(
            self._sink.write_file, skill_dir, f"{safe_name}/{_safe_rel}", content)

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
    def _incomplete_skill_files(skills: dict) -> list:
        _bad: list = []
        for _name, files in skills.items():
            _ok, _missing = validate_skill_files(files, _name)
            if not _ok:
                _bad.append(f"{_name} missing {', '.join(_missing[:10])}")
        return _bad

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
                       missing_refs: dict | None = None) -> str:
        _skill_dir = self._skill_target_dir()
        _bound = str(task.get("skill") or "").strip()
        _settled = {n for n, rels in (written or {}).items() if SKILL_MD_FILENAME in rels}
        await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL, reason)
        _marked: list = []
        for _name in dict.fromkeys([n for n in [*skill_names, _bound] if n]):
            try:
                _safe_name = _normalize_rel_path(_name)
            except ValueError:
                continue
            if _safe_name in _settled:
                continue
            try:
                await asyncio.to_thread(
                    self._sink.write_file, _skill_dir,
                    f"{_safe_name}/{FALLBACK_FILENAME}",
                    skill_fallback_notice_text(_name, reason, "sandbox_materialize", _skill_dir))
                _marked.append(_safe_name)
            except Exception as e:
                log.warning(f"{self._log_tag}fallback notice write failed for {_name}: {e}")
        task["_skill_materialize"] = {"status": "degraded", "detail": reason,
                                      "skill_dir": _skill_dir}
        return self._replace_skill_dir(prompt) + self._degrade_notice(
            _skill_dir, reason, _marked, _settled, set((missing_refs or {})),
            skill_name=_bound)

    @staticmethod
    def _degrade_notice(skill_dir: str, reason: str, fallback_written: list,
                        entry_landed: set, refs_missing: set,
                        skill_name: str = "") -> str:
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
        if not _states:
            _states.append("No skill content was written to the skill directory.")
        _name = (skill_name or (fallback_written[0] if fallback_written else "")
                 or "<skill>")
        return (f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir} "
                f"(degraded): {reason}. {' '.join(_states)} "
                f"{skill_recovery_hint_text(_name, skill_dir)}")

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
        return prompt.replace("{{SKILL_DIR}}", _skill_dir)
