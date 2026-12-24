"""SkillMaterializer——skill 物化 + {{SKILL_DIR}} 替换。

独立类，不依赖 KnowledgeMaterializer 或 FileContentResolver。
依赖 FileSink 接口（Bridge），不直接碰 sandbox。

降级链（OBS zip → skill_files 文本，是降级关系）：
① 有 OBS URL → sink.upload_skill 下载
   成功 → 结束
   失败 → 降级到 skill_files
② skill_files 文本写入 → sink.write_file
   成功 → 结束
   失败 → 抛 SkillMaterializeError（skill 是 agent 前置依赖）
③ 都没有（无 OBS URL 且无 skill_files）
   → 不物化，替换 {{SKILL_DIR}}，继续

日志上报通过 progress 回调（async），不直接依赖 client。
"""

import json
import asyncio
import logging

from src.domains.runtime.engine.skill_materialize import (
    FALLBACK_FILENAME,
    SKILL_MD_FILENAME,
    _normalize_rel_path,
    parse_skill_md_references_text,
    skill_fallback_notice_text,
    split_obs_reference,
    validate_skill_files,
)

log = logging.getLogger(__name__)


def _is_entry_rel(rel: str) -> bool:
    """SKILL.md 入口判据唯一实现: 写入器与完备性判定共用, 防两份拷贝漂移。

    精确剥离 ``./`` 前缀（可重复），不按字符集 lstrip——后者会把 ``.SKILL.md``、
    ``../../SKILL.md`` 都认成入口。"""
    v = str(rel).strip()
    while v.startswith("./"):
        v = v[2:]
    return v == SKILL_MD_FILENAME


class MaterializeStage:
    """物化阶段常量——不裸写字符串，防止拼写错误。

    progress 回调的 stage 参数用这些常量，不裸写字符串。
    """
    SKILL_UPLOADED = "skill_uploaded"
    SKILL_UPLOAD_FAIL = "skill_upload_fail"
    SKILL_MATERIALIZED = "skill_materialized"
    SKILL_MATERIALIZE_FAIL = "skill_materialize_fail"
    SKILL_FAIL = "skill_fail"
    PROJECT_INFO_MATERIALIZED = "project_info_materialized"
    KNOWLEDGE_MATERIALIZED = "knowledge_materialized"
    KNOWLEDGE_FAIL = "knowledge_fail"


class SkillMaterializeError(Exception):
    """skill 物化失败——降级链全部失败时抛出，cloud_worker catch 后中断任务。"""
    pass


class SkillMaterializer:
    """Skill 物化——OBS zip → skill_files 降级 + {{SKILL_DIR}} 替换。

    依赖 FileSink 接口（Bridge），不直接碰 sandbox。
    日志上报通过 progress 回调（async），不直接依赖 client。
    """

    def __init__(self, sink, env: dict, progress=None, log_tag: str = ""):
        """
        Args:
            sink: FileSink 实例（Bridge 注入）
            env: 环境变量 dict（取 SKILL_OBS_URL）
            progress: async 回调 (stage: str, detail: str) -> None，用于日志上报。
                      吞异常，不影响主流程。
            log_tag: 日志前缀（如 "|engine:hermes"）
        """
        self._sink = sink
        self._env = env
        self._progress_cb = progress
        self._log_tag = log_tag

    async def _progress(self, stage: str, detail: str = "") -> None:
        """日志上报——吞异常，不影响主流程。"""
        if not self._progress_cb:
            return
        try:
            await self._progress_cb(stage, detail)
        except Exception:
            pass

    async def materialize(self, task: dict, prompt: str) -> str:
        """物化 skill + 替换 {{SKILL_DIR}}，返回替换后的 prompt。

        来源三态：有 OBS 引用键（``__obs_key__``）时由 claim 现签的 ``SKILL_OBS_URL``
        取原始 zip；只有内联内容时逐文件落盘；两者都无且任务绑定了技能时按
        ``MaterializeStage.SKILL_MATERIALIZE_FAIL`` 语义留下可读降级原因。
        提供了 OBS URL 且下载失败、又没有内容源时抛 SkillMaterializeError
        （skill 是 agent 前置依赖，不能带空目录继续跑）。
        """
        _skill_obs_url = self._env.get("SKILL_OBS_URL", "")
        _skill_name = str(task.get("skill") or "").strip()
        _skills, _ref_keys = self._split_skill_files(task.get("skill_files", ""))

        # ③ 无任何来源：标记在但没有签名 URL → 平台承诺下发却拿不到内容，降级并留痕；
        #    只有绑定名没有载荷 → 沙箱镜像可能自带该技能，仅留痕，不写 FALLBACK、不加提示。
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

        # ① OBS zip 直连
        if _skill_obs_url:
            try:
                await asyncio.to_thread(self._sink.upload_skill, _skill_obs_url)
                log.info(f"{self._log_tag}skill uploaded: url={_skill_obs_url[:60]}")
                await self._progress(MaterializeStage.SKILL_UPLOADED, f"url={_skill_obs_url[:60]}")
                _materialized = True
            except Exception as e:
                log.warning(f"{self._log_tag}skill OBS upload failed, fallback to skill_files: {e}")
                await self._progress(MaterializeStage.SKILL_UPLOAD_FAIL, f"err={e}")

        # ② skill_files 文本降级（OBS 失败或无 OBS URL 时）
        # 物化成功 = 该技能的条目全部写成功、含 SKILL.md、且 SKILL.md 声明的 references
        # 都已落地——与引擎侧 `validate_skill_dir` 同一判据（单文件写成功不代表可用，
        # references 缺席的 SKILL.md 读下去就是静默缺内容）。
        # 写沙箱前先用内容判完整：缺 SKILL.md 或声明的 references 的包不许进 sink
        # （sink 只有 write_file，写了一半无法回滚），直接按 fail-closed 抛出；
        # 写入期失败（单文件写错、路径越界）仍由 _degrade 留痕。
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

        # 替换 {{SKILL_DIR}}
        return self._replace_skill_dir(prompt)

    def _split_skill_files(self, raw) -> tuple[dict, dict]:
        """解析 ``task['skill_files']`` → ``(可落盘内容, OBS 引用键)``。

        载荷按技能名分桶，桶内可能是全量内容，也可能只有
        ``__obs_key__`` 引用标记（派发侧对 OBS 技能只存对象键）。
        """
        if not raw:
            return {}, {}
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            # 载荷不可解析与「根本没有载荷」必须可区分, 否则现场无法定位
            log.warning(f"{self._log_tag}skill_files payload unparseable, "
                        f"treated as no skill_files: {e}")
            return {}, {}
        if not isinstance(parsed, dict):
            return {}, {}
        _content: dict[str, dict] = {}
        _refs: dict[str, str] = {}
        for _name, _files in parsed.items():
            _body, _key = split_obs_reference(_files)
            # 空内容文件（如空的 scripts/__init__.py）是合法包内条目，只有 None 表示缺席。
            _body = {rel: body for rel, body in _body.items() if body is not None}
            if _body:
                _content[str(_name)] = _body
            if _key:
                _refs[str(_name)] = _key
        return _content, _refs

    async def _write_skill_files(self, skills: dict) -> tuple[dict, list]:
        """逐文件落盘；返回 ``({skill: [rel...]}, [失败原因...])``。

        ``SKILL.md`` 放在该技能其它条目全部写成功之后才写：sink 只有
        ``write_file``/``upload_skill``，没有删除或 rename，已写成的半包文件无法回滚
        （FileSink 协议不加删除能力，远端各 provider 也没有统一删除接口）。让入口文件
        最后落地，失败态目录就不带可读的 SKILL.md——调用方不会照着残缺正文执行，降级
        文案里的「没有可用技能内容」也与目录实况一致。
        """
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
        """写一个技能里除 SKILL.md 之外的条目；返回 ``(已落地 rel, 失败原因)``。"""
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
        """SKILL.md 声明却未落地的 references（与引擎侧 ``validate_skill_dir`` 同判据）。

        沙箱侧此时 SKILL.md 正文还在内存载荷里，用引擎侧同一个解析入口
        ``parse_skill_md_references_text``，两条物化路径对「技能可用」只留一套判据。
        """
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
        """写沙箱前的内存完整性判定：与引擎侧 ``validate_skill_dir`` 同判据。

        返回不可用技能的说明（空列表表示全部可落盘）。sink 只有 write_file、
        落盘后无法回滚，内容不完整的包必须在写入前拒绝。
        """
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
        """物化失败 → 可读降级原因落到结果、进度、技能目录与 prompt。

        目录内写 ``FALLBACK.md``（不是 SKILL.md），调用方据此判定「有目录无内容」
        并取回权威技能内容，而不是静默读空目录。已落地 ``SKILL.md`` 的技能不写
        FALLBACK——与引擎侧 ``write_skill_fallback`` 的 SKILL.md 存在守卫同向：可用
        目录不被降级标注覆盖。这类技能目录里同时有可读的 SKILL.md，所以 notice 必须
        逐个说明它缺的是什么（见 ``_degrade_notice``），不能沿用「没有可用内容」的措辞。
        """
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
            _skill_dir, reason, _marked, _settled, set((missing_refs or {})))

    @staticmethod
    def _degrade_notice(skill_dir: str, reason: str, fallback_written: list,
                        entry_landed: set, refs_missing: set) -> str:
        """prompt 里的降级说明——按本次实际写入结果生成，不预告没写成的文件。

        ``FALLBACK.md`` 只落在没有 SKILL.md 的技能目录，所以文案分两态：拿到 FALLBACK
        的技能目录没有任何可用内容；SKILL.md 已落地但声明的 references 缺席的技能
        目录留着可读正文，必须点明它不可照做，否则调用方会顺着残缺引用执行。
        """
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
        return (f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir} "
                f"(degraded): {reason}. {' '.join(_states)} "
                f"Resolve the skill by name (`grape skills search --q <skill> --json-out`) "
                f"and read it by id (`grape skills detail --skill_id <id> --json-out`) "
                f"before proceeding.")

    def _skill_target_dir(self) -> str:
        """skill 物化目标目录——物化与 ``{{SKILL_DIR}}`` 替换共用（复审 F6）。

        推导顺序（两路必须同值，避免占位符指向未写入目录）：
        ① sink 显式 ``skill_dir``；
        ② repo 外资产根 ``asset_dir``/skills（CubeSandbox 等已迁移 sink）；
        ③ repo 根 ``repo_dir``/.skills（DevBox 等尚未迁移 sink 的兼容回退）；
        ④ ``asset_paths.SKILLS_DIR``（repo/asset 全空的极端 sink 兜底）。
        """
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

    def _replace_skill_dir(self, prompt: str) -> str:
        """替换 {{SKILL_DIR}} 占位符（与物化目标同源，Issue #5452）。"""
        _skill_dir = self._skill_target_dir()
        return prompt.replace("{{SKILL_DIR}}", _skill_dir)
