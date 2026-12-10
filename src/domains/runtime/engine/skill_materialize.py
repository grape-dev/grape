# -*- coding: utf-8 -*-

import os

import logging

import re

import shutil

import uuid

import zipfile

# 模块级 logger：下面的降级/兜底日志必须独立于 src.kernel.config，
# 否则 kernel.config 导入失败（worker 裁剪场景）时 _logging 未定义 → NameError
# 会把整个任务执行协程炸掉（任务停在 running，被 orphan 回收直到 attempts cap）。
_log_fallback = logging.getLogger(__name__)

try:
    from src.kernel.config import log as _log
except Exception:  # pragma: no cover
    _log = _log_fallback

TMP_PREFIX = ".tmp"

FALLBACK_FILENAME = "FALLBACK.md"

# Issue #6209：任务书引用目标仓内基线来源标记（与平台注册版来源并存）。
TASKBOOK_BASELINE_SOURCE = "taskbook_repo"

_CROSS_SKILL_LOGGED: set = set()

def _extract_cross_skill_prefix(ref: str, skill_name: str) -> str:
    head = ref.split("references/", 1)[0]
    if not head:
        return ""
    owner = head.rstrip("/").rsplit("/", 1)[-1]
    if owner and owner != skill_name:
        return owner
    return ""

def _rmtree_safe(path: str):
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass

def parse_skill_md_references(skill_md_path: str, skill_name: str = "") -> list:
    refs = []
    skill_name = (skill_name
                  or os.path.basename(os.path.dirname(os.path.abspath(skill_md_path)))
                  or "").strip()
    skipped = 0
    try:
        with open(skill_md_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except Exception:
        return refs
    for m in re.finditer(r"(?:([\w.-]+)/)?(references/[\w./-]+\.[\w]+)", text):
        prefix = m.group(1) or ""
        r = m.group(2).strip()
        if not r:
            continue
        if prefix and prefix != skill_name:
            skipped += 1
            continue
        if r not in refs:
            refs.append(r)
    if skipped and skill_name:
        key = f"{skill_name}:{skill_md_path}"
        if key not in _CROSS_SKILL_LOGGED:
            _CROSS_SKILL_LOGGED.add(key)
            _log.info(f"[skill] skipped {skipped} cross-skill refs for skill {skill_name}")
    return refs

def validate_skill_dir(skill_dir: str, expected_files=None, baseline_dir=None,
                       scope: str = "") -> tuple:
    missing = []
    if not os.path.isdir(skill_dir):
        return False, [skill_dir], [], {"baseline_available": False, "extra": [],
                                        "missing": [], "version": {}}
    skill_md = os.path.join(skill_dir, "SKILL.md")
    if not os.path.isfile(skill_md):
        missing.append("SKILL.md")
    for rel in (expected_files or []):
        try:
            rel = _normalize_rel_path(rel)
        except ValueError:
            # 非法路径 fail closed：计入 missing，不放行
            missing.append(str(rel))
            continue
        if rel and rel != "SKILL.md" and not os.path.isfile(os.path.join(skill_dir, rel)):
            missing.append(rel)
    if os.path.isfile(skill_md):
        for ref in parse_skill_md_references(skill_md):
            if not os.path.isfile(os.path.join(skill_dir, ref)):
                missing.append(ref)
    extra = []
    version_drift = None
    if baseline_dir is not None or scope:
        base = baseline_dir or resolve_baseline_dir(
            os.path.basename(os.path.normpath(skill_dir)))
        drift = compute_skill_drift(skill_dir, base)
        extra = drift.get("extra") or []
        version_drift = drift
    return (not missing), missing, extra, version_drift

def _atomic_install(tmp_dir: str, dst_dir: str) -> None:
    if os.path.isdir(dst_dir):
        ok = validate_skill_dir(dst_dir)[0]
        if ok:
            _rmtree_safe(tmp_dir)
            return
        _rmtree_safe(dst_dir)
    parent = os.path.dirname(dst_dir)
    os.makedirs(parent, exist_ok=True)
    os.rename(tmp_dir, dst_dir)

def materialize_skill_files_atomic(skills_root: str, skill_name: str, files: dict,
                                   baseline_dir=None, scope: str = "",
                                   meta: dict | None = None) -> tuple:
    if not skill_name:
        return False, "empty skill_name"
    if not files:
        return False, "empty skill_files"
    os.makedirs(skills_root, exist_ok=True)
    tmp_dir = os.path.join(skills_root, f"{TMP_PREFIX}-{skill_name}-{uuid.uuid4().hex[:8]}")
    try:
        expected = []
        for rel, content in (files or {}).items():
            try:
                rel = _normalize_rel_path(rel)
            except ValueError:
                _rmtree_safe(tmp_dir)
                return False, f"illegal relative path: {rel}"
            dest = os.path.join(tmp_dir, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(content if isinstance(content, str) else str(content))
            expected.append(rel)
        ok, missing, _extra, _vd = validate_skill_dir(tmp_dir, expected)
        if not ok:
            _rmtree_safe(tmp_dir)
            return False, f"skill_files incomplete, missing: {', '.join(missing[:10])}"
        _ok_drift, _drift_reason = _apply_baseline_check(
            tmp_dir, skill_name, baseline_dir, scope, meta)
        if not _ok_drift:
            _rmtree_safe(tmp_dir)
            return False, _drift_reason
        dst = os.path.join(skills_root, skill_name)
        _atomic_install(tmp_dir, dst)
        return True, ""
    except Exception as e:
        _rmtree_safe(tmp_dir)
        return False, f"skill_files materialize failed: {e}"

def materialize_skill_zip_atomic(skills_root: str, zip_bytes: bytes,
                                 baseline_dir=None, scope: str = "",
                                 meta: dict | None = None) -> tuple:
    if not zip_bytes:
        return False, [], "empty zip bytes"
    os.makedirs(skills_root, exist_ok=True)
    tmp_root = os.path.join(skills_root, f"{TMP_PREFIX}-zip-{uuid.uuid4().hex[:8]}")
    try:
        import io

        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            zf.extractall(tmp_root)
            for info in zf.infolist():
                mode = info.external_attr >> 16
                if mode and not info.is_dir():
                    p = os.path.join(tmp_root, info.filename)
                    if os.path.isfile(p):
                        os.chmod(p, mode & 0o777)
        top_dirs = [d for d in sorted(os.listdir(tmp_root))
                    if os.path.isdir(os.path.join(tmp_root, d))]
        if not top_dirs:
            _rmtree_safe(tmp_root)
            return False, [], "zip has no top-level skill dir"
        installed = []
        reasons = []
        for d in top_dirs:
            src = os.path.join(tmp_root, d)
            expected = []
            for root, _dirs, fnames in os.walk(src):
                for fn in fnames:
                    full = os.path.join(root, fn)
                    expected.append(os.path.relpath(full, src))
            ok, missing, _extra, _vd = validate_skill_dir(src, expected)
            if not ok:
                reasons.append(f"{d}: missing {', '.join(missing[:10])}")
                continue
            _skill_meta = {}
            _ok_drift, _drift_reason = _apply_baseline_check(
                src, d, baseline_dir, scope, _skill_meta)
            if not _ok_drift:
                reasons.append(f"{d}: {_drift_reason}")
                continue
            if isinstance(meta, dict):
                meta.setdefault("skills", {})[d] = _skill_meta
            _atomic_install(src, os.path.join(skills_root, d))
            installed.append(d)
        _rmtree_safe(tmp_root)
        if not installed:
            return False, [], "; ".join(reasons) or "zip validation failed"
        if reasons:
            return True, installed, "; ".join(reasons)
        return True, installed, ""
    except Exception as e:
        _rmtree_safe(tmp_root)
        return False, [], f"zip materialize failed: {e}"

def materialize_skill_dir_atomic(skills_root: str, skill_name: str, src_dir: str,
                                 baseline_dir=None, scope: str = "",
                                 meta: dict | None = None) -> tuple:
    if not skill_name or not os.path.isdir(src_dir):
        return False, f"local skill dir invalid: {src_dir}"
    os.makedirs(skills_root, exist_ok=True)
    tmp_dir = os.path.join(skills_root, f"{TMP_PREFIX}-{skill_name}-{uuid.uuid4().hex[:8]}")
    try:
        shutil.copytree(src_dir, tmp_dir)
        expected = []
        for root, _dirs, fnames in os.walk(tmp_dir):
            for fn in fnames:
                expected.append(os.path.relpath(os.path.join(root, fn), tmp_dir))
        ok, missing, _extra, _vd = validate_skill_dir(tmp_dir, expected)
        if not ok:
            _rmtree_safe(tmp_dir)
            return False, f"local skill incomplete, missing: {', '.join(missing[:10])}"
        _ok_drift, _drift_reason = _apply_baseline_check(
            tmp_dir, skill_name, baseline_dir, scope, meta)
        if not _ok_drift:
            _rmtree_safe(tmp_dir)
            return False, _drift_reason
        _atomic_install(tmp_dir, os.path.join(skills_root, skill_name))
        return True, ""
    except Exception as e:
        _rmtree_safe(tmp_dir)
        return False, f"local skill materialize failed: {e}"

def write_skill_fallback(skills_root: str, skill_name: str,
                         reason: str = "", stage: str = "") -> bool:
    if not skill_name:
        return False
    dst = os.path.join(skills_root, skill_name)
    try:
        if os.path.isfile(os.path.join(dst, "SKILL.md")):
            return False
        os.makedirs(dst, exist_ok=True)
        content = (
            "# Skill Materialization Fallback Notice\n\n"
            "This is NOT a SKILL.md - it is a degraded-delivery notice (Issue #607).\n"
            "Skill materialization failed and this directory has no skill content.\n\n"
            f"- Skill name: {skill_name}\n"
            f"- Failed stage: {stage or 'unknown'}\n"
            f"- Failure reason: {reason or 'unknown'}\n"
            f"- Local directory: {dst}\n\n"
            "## How to recover\n\n"
            "Fetch the authoritative skill content with:\n\n"
            f"    grape skills detail --skill {skill_name}\n\n"
            "(or call the platform skills API), then follow the retrieved SKILL.md\n"
            "instructions. This matches the [Skill Materialization Notice] in the\n"
            "task prompt, which refers to the same `grape skills detail` path.\n"
        )
        with open(os.path.join(dst, FALLBACK_FILENAME), "w", encoding="utf-8") as f:
            f.write(content)
        _log_fallback.warning(
            f"[skill] fallback file written: skill={skill_name} "
            f"stage={stage or 'unknown'} dir={dst} reason={reason or 'unknown'}")
        return True
    except Exception as e:
        _log_fallback.error(
            f"[skill] fallback file write failed: skill={skill_name} "
            f"stage={stage}: {e}")
        return False

# Issue #6523：职责 CLI 命令卡。仅 soul-only 任务物化——skill 节点自带
# references/grape-cli-reference.md，重复注入只会无端扩大上下文。
CLI_REFERENCE_DIRNAME = "_cli-reference"
CLI_REFERENCE_ROLES = frozenset(("vod", "issue", "coding", "qa", "sre", "chat"))

def is_soul_only_task(skill_name: str, env: dict | None = None,
                      evt: dict | None = None) -> bool:
    """判定任务是否 soul-only：skill 为空且带 Soul 标记。

    标记来源二选一：worker 侧 env ``GRAPE_SOUL_NODE=1``（#5999 快照下发），
    direct 侧 evt ``_soul`` 正文（#5999 派发写入）。两者皆无 → 老场景/技能节点。
    """
    if str(skill_name or "").strip():
        return False
    if str((env or {}).get("GRAPE_SOUL_NODE") or "") == "1":
        return True
    if str((evt or {}).get("GRAPE_SOUL_NODE") or "") == "1":
        return True
    return bool(str((evt or {}).get("_soul") or "").strip())

def _cli_reference_assets_dir() -> str:
    """命令卡入库目录（``assets/cli-reference``）；允许环境变量覆盖便于部署/测试。"""
    override = str(os.environ.get("GRAPE_CLI_REFERENCE_ASSETS_DIR") or "").strip()
    if override:
        return override
    return os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "..", "..", "..", "assets", "cli-reference"))

def read_cli_reference_asset(agent_type: str) -> tuple:
    """读取职责命令卡资产；返回 ``(content, source)``。缺失/非法职责返回 ``("", 原因)``。"""
    role = str(agent_type or "").strip()
    if role not in CLI_REFERENCE_ROLES:
        return "", f"cli reference card role unsupported: {role or '(empty)'}"
    path = os.path.join(_cli_reference_assets_dir(), f"cli-reference-{role}.md")
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read(), path
    except OSError:
        return "", f"cli reference card missing: {path}"

def _atomic_write_text(dest: str, content: str) -> None:
    parent = os.path.dirname(dest)
    os.makedirs(parent, exist_ok=True)
    tmp = f"{dest}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, dest)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

def materialize_cli_reference_card(skills_root: str, agent_type: str) -> dict:
    """把职责命令卡原子写入 ``skills_root/_cli-reference/``（幂等）。

    返回 ``{"status": ok|missing|degraded, "detail", "path", "rel", "sha"}``；
    调用方必须在 ``status != ok`` 时降级（不出 prompt 指针、留痕），不得阻断任务。
    """
    role = str(agent_type or "").strip()
    result = {"status": "missing", "detail": "", "path": "", "rel": "", "sha": ""}
    content, source = read_cli_reference_asset(role)
    if not content:
        result["detail"] = source
        return result
    rel = f"{CLI_REFERENCE_DIRNAME}/cli-reference-{role}.md"
    dest = os.path.join(skills_root, CLI_REFERENCE_DIRNAME, f"cli-reference-{role}.md")
    result["sha"] = hashlib.sha1(content.encode("utf-8")).hexdigest()[:8]
    try:
        if os.path.isfile(dest):
            with open(dest, "r", encoding="utf-8", errors="ignore") as f:
                if f.read() == content:
                    result.update(status="ok", path=dest, rel=rel)
                    return result
        _atomic_write_text(dest, content)
        result.update(status="ok", path=dest, rel=rel)
    except Exception as e:
        result.update(status="degraded",
                      detail=f"cli reference card write failed: {e}")
    return result

def cli_reference_pointer_line(path: str) -> str:
    """soul-only prompt 的唯一 CLI 卡指针（一行指向可读文件，不内联命令）。"""
    return (f"\n\ngrape CLI 命令全集（本职责）: {path}\n"
            "——动手前用 read 工具按需查阅；认证与安装说明在文件头部。")

def materialize_skill_with_fallback(skills_root: str, skill_name: str, primary,
                                     agent_type: str = "",
                                     agent_type_fallback=None,
                                     scope: str = "", skill_type: str = "",
                                     skill_id: int = 0, baseline_dir=None) -> dict:
    result = {"status": "degraded", "detail": "", "skill_dir": ""}
    try:
        kind, payload = primary() if callable(primary) else ("none", "no primary source")
    except Exception as e:
        kind, payload = "none", f"primary source error: {e}"

    # Issue #1635 review：scope/skill_id 支持惰性取值（callable）。服务端主渠道的来源
    # meta 由 primary() 执行时才写入，若调用点在参数求值阶段直接读取 dict 会恒为空
    # （scope="" skill_id=0），导致 direct/服务端主链路漂移校验被完全跳过。
    if callable(scope):
        try:
            scope = scope() or ""
        except Exception:
            scope = ""
    if callable(skill_id):
        try:
            skill_id = int(skill_id() or 0)
        except Exception:
            skill_id = 0

    # baseline_dir=None 且未指定 scope → 不做漂移校验（向后兼容旧调用）
    _baseline = baseline_dir if baseline_dir is not None else ("" if scope else None)
    _meta: dict = {}

    ok, reason = False, ""
    if kind == "zip":
        _zip_ok, _skills, reason = materialize_skill_zip_atomic(
            skills_root, payload or b"", baseline_dir=_baseline, scope=scope, meta=_meta)
        ok = _zip_ok
        # Issue #564 review：zip 部分成功（或全成功）都必须确认目标 skill_name
        # 属于实际 installed 列表，否则视为未物化 → 进入官方包回退链。
        if ok and skill_name and skill_name not in (_skills or []):
            ok = False
            reason = (f"target skill '{skill_name}' not in materialized list "
                      f"[{', '.join(_skills or [])}]")
        if not ok and not reason:
            reason = "zip materialize failed"
    elif kind == "files":
        ok, reason = materialize_skill_files_atomic(
            skills_root, skill_name, payload or {},
            baseline_dir=_baseline, scope=scope, meta=_meta)
    elif kind == "dir":
        ok, reason = materialize_skill_dir_atomic(
            skills_root, skill_name, payload, baseline_dir=_baseline, scope=scope, meta=_meta)

    if ok:
        result["status"] = "ok"
        result["skill_dir"] = os.path.join(skills_root, skill_name) if skill_name else skills_root
        return _finalize_skill_result(
            result, skills_root, skill_name, skill_id, scope, skill_type,
            _baseline, _meta, kind)

    # 主渠道失败/缺失 → 回退官方技能包（resolve_official_skill_path → 本地目录 copytree）
    _fb_reason = reason if kind != "none" else (payload or "skill source unavailable")
    try:
        from src.kernel.config import resolve_official_skill_path
        _official = resolve_official_skill_path(skill_name or "")
    except Exception as e:
        _official = ""
        _log.warning(f"skill fallback resolve failed for {skill_name}: {e}")
    if _official and os.path.isfile(_official):
        _fb_official_name = skill_name or os.path.basename(os.path.dirname(_official))
        ok2, reason2 = materialize_skill_dir_atomic(
            skills_root, _fb_official_name, os.path.dirname(_official))
        if ok2:
            result["status"] = "fallback"
            result["detail"] = f"primary skill source failed ({_fb_reason}); " \
                               f"materialized official skill package instead"
            result["skill_dir"] = os.path.join(skills_root, _fb_official_name)
            # Issue #3914 D：回退结果带替身技能名（declared_fallback 判定的单点来源，
            # 调用点无需用 basename(skill_dir) 反推）
            result["skill_name"] = _fb_official_name
            # 官方回退内容与来源口径一致：scope=official，skill_id 未知记 0（不使用主
            # 渠道 skill_id，避免「主来源 id + 官方 digest」溯源错配，review）。
            result.update(build_skill_drift_and_source(
                skills_root, _fb_official_name, 0, "official", skill_type,
                _baseline if _baseline is not None else ""))
            return result
        _fb_reason = f"{_fb_reason}; official fallback failed ({reason2})"
    else:
        _fb_reason = f"{_fb_reason}; official skill package not found"

    # Issue #617：按名未命中 → 按 agent_type 回退官方检查器（resolver 由服务端注入）
    if agent_type and callable(agent_type_fallback):
        _fb_skill = {}
        try:
            _fb_skill = agent_type_fallback(agent_type) or {}
        except Exception as e:
            _log.warning(f"agent_type fallback resolve failed for {agent_type}: {e}")
        _fb_name = str(_fb_skill.get("skill_name") or "")
        _fb_dir = str(_fb_skill.get("skill_dir") or "")
        _fb_id = int(_fb_skill.get("skill_id") or 0)
        if _fb_name and _fb_dir and os.path.isfile(os.path.join(_fb_dir, "SKILL.md")):
            ok3, reason3 = materialize_skill_dir_atomic(skills_root, _fb_name, _fb_dir)
            if ok3:
                result["status"] = "fallback"
                result["skill_dir"] = os.path.join(skills_root, _fb_name)
                result["skill_id"] = _fb_id
                # Issue #3914 D：同上，替身技能名随结果返回（门禁按它判 declared_fallback）
                result["skill_name"] = _fb_name
                result["detail"] = (
                    f"skill '{skill_name}' not found ({_fb_reason}); materialized official "
                    f"checker '{_fb_name}' for agent_type '{agent_type}' instead "
                    f"(fetch via `grape skills detail --skill_id {_fb_id}`)")
                # review：agent_type 回退同样构造 source/drift（官方检查器 scope=official）
                result.update(build_skill_drift_and_source(
                    skills_root, _fb_name, _fb_id, "official", skill_type,
                    _baseline if _baseline is not None else ""))
                return result
            _fb_reason = f"{_fb_reason}; agent_type checker fallback failed ({reason3})"

    result["status"] = "degraded"
    result["detail"] = _fb_reason
    result["source"] = {"skill_id": int(skill_id or 0), "scope": scope or "unknown",
                        "type": skill_type or "", "version": "unknown", "digest": ""}
    result["drift"] = compute_skill_drift("", "")
    return result

def _scan_materialized_skills(skill_dir: str) -> list:
    skills = []
    try:
        for entry in sorted(os.listdir(skill_dir)):
            if entry.startswith(TMP_PREFIX):
                continue
            if os.path.isfile(os.path.join(skill_dir, entry, "SKILL.md")):
                skills.append(entry)
    except Exception:
        pass
    return skills

# Issue #887：evt 携带一致性判定结果的契约键（event_pipeline / scheduler 共用，
# 消除跨 ~500 行的魔法字符串隐式耦合；缺失时调用方显式降级放行 + 告警）。
SKILL_CONSISTENCY_KEY = "_skill_consistency"

def skill_mismatch_error(sv: dict) -> str:
    _reason = (sv or {}).get("reason") or "skill consistency check failed"
    return f"[skill_mismatch] {_reason}"

def _verify_skill_execution_consistency_core(skill_name: str, skill_dir: str,
                                             skill_fallback: dict | None = None,
                                             extra_scan_dirs: list | None = None,
                                             skill_origin: str = "") -> dict:
    bound = (skill_name or "").strip()
    _origin = (skill_origin or "").strip()
    if _origin not in ("context_named", "explicit"):
        _origin = ""
    result = {"ok": True, "bound": bound, "actual": bound,
              "source": _origin or "bound", "reason": "", "local_cache": []}
    if not bound:
        result.update({"actual": "", "source": "unbound",
                       "reason": "no bound skill; engine local cache may apply as fallback"})
        return result
    from src.domains.runtime.engine.health import check_skill_consistency
    if os.path.isfile(os.path.join(skill_dir, bound, "SKILL.md")):
        result["reason"] = "bound skill materialized"
        return result
    _fb_name = str(((skill_fallback or {}).get("skill_name")) or "").strip()
    if _fb_name and os.path.isfile(os.path.join(skill_dir, _fb_name, "SKILL.md")):
        _chk = check_skill_consistency(bound, _fb_name, declared=True)
        result.update({"actual": _fb_name, "source": "declared_fallback",
                       "ok": _chk["ok"], "reason": _chk["detail"]})
        return result
    # 引擎原生缓存（extra_scan_dirs）：绑定同名技能存在 → 引擎按绑定名加载，内容一致
    _extra = [d for d in (extra_scan_dirs or []) if d and os.path.isdir(d)]
    _extra_others: list[str] = []
    for _d in _extra:
        _extra_others.extend(s for s in _scan_materialized_skills(_d) if s != bound)
    # 绑定未物化：任务技能目录本地缓存若存在其它技能，执行将由缓存决定 → 拒绝（fail-fast）
    # （seq=46108 原始场景：残留优先于 FALLBACK.md，杜绝静默跑错流程）
    _others = [s for s in _scan_materialized_skills(skill_dir) if s != bound]
    if _others:
        result.update({"ok": False, "actual": _others[0], "source": "local_cache",
                       "reason": (f"bound skill '{bound}' not materialized while local skill "
                                  f"cache holds other skill(s) [{', '.join(_others[:5])}]; "
                                  f"refusing execution to prevent silent wrong-skill run "
                                  f"(Issue #887)"),
                       "local_cache": _others})
        return result
    if os.path.isfile(os.path.join(skill_dir, bound, FALLBACK_FILENAME)):
        result.update({"source": "degraded_recovery",
                       "reason": ("bound skill not materialized; FALLBACK.md instructs "
                                  "authoritative fetch via `grape skills detail` "
                                  "(Issue #607 recovery, actual stays bound)"),
                       "local_cache": _extra_others[:10]})
        return result
    if any(os.path.isfile(os.path.join(_d, bound, "SKILL.md")) for _d in _extra):
        result.update({"source": "engine_native",
                       "reason": ("bound skill not materialized in task skill dir but "
                                  "present in engine native skill cache; engine loads "
                                  "the bound skill by name (Issue #887)"),
                       "local_cache": _extra_others[:10]})
        return result
    # 引擎原生缓存残留（seq=46108 原生缓存版）：绑定无处可加载 + 原生缓存持有其它
    # 技能 + 无 FALLBACK.md 权威取回指引 → 引擎将随原生缓存跑错技能 → 拒绝。
    if _extra_others:
        result.update({"ok": False, "actual": _extra_others[0], "source": "engine_native",
                       "reason": (f"bound skill '{bound}' not materialized anywhere while "
                                  f"engine native skill cache holds other skill(s) "
                                  f"[{', '.join(_extra_others[:5])}]; refusing execution "
                                  f"to prevent silent wrong-skill run (Issue #887)"),
                       "local_cache": _extra_others[:10]})
        return result
    result.update({"source": "missing",
                   "reason": "bound skill not materialized and no local cache content; "
                             "prompt instructs authoritative fetch"})
    return result

def verify_skill_execution_consistency(skill_name: str, skill_dir: str,
                                       skill_fallback: dict | None = None,
                                       extra_scan_dirs: list | None = None,
                                       taskbook_check: dict | None = None,
                                       skill_origin: str = "") -> dict:
    result = _verify_skill_execution_consistency_core(
        skill_name, skill_dir, skill_fallback=skill_fallback,
        extra_scan_dirs=extra_scan_dirs, skill_origin=skill_origin)
    check = taskbook_check if isinstance(taskbook_check, dict) else {}
    if check.get("fork"):
        result.update({
            "ok": False,
            "source": "taskbook_version_fork",
            "reason": str(check.get("reason") or (
                f"skill version fork: materialized snapshot="
                f"{check.get('package') or 'unknown'} vs task-book in-repo "
                f"baseline={check.get('baseline') or 'unknown'} (Issue #6209)")),
            "taskbook": check,
        })
    elif check:
        result["taskbook"] = check
    return result

import hashlib

def _normalize_rel_path(rel) -> str:
    original = str(rel)
    rel = original[2:] if original.startswith("./") else original
    if not rel or rel == ".":
        raise ValueError(f"illegal relative path: {original}")
    if rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel):
        raise ValueError(f"illegal relative path: {original}")
    if any(seg == ".." for seg in re.split(r"[\\/]", rel)):
        raise ValueError(f"illegal relative path: {original}")
    return rel

def collect_manifest(skill_dir: str) -> list:
    manifest = []
    if not skill_dir or not os.path.isdir(skill_dir):
        return manifest
    for root, dirs, fnames in os.walk(skill_dir):
        dirs[:] = [d for d in dirs if not d.startswith(TMP_PREFIX)]
        for fn in fnames:
            if fn in MANIFEST_EXCLUDE_NAMES:
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, skill_dir).replace(os.sep, "/")
            manifest.append(rel)
    return sorted(manifest)

def package_digest(skill_dir: str) -> str:
    h = hashlib.sha256()
    for rel in collect_manifest(skill_dir):
        try:
            size = os.path.getsize(os.path.join(skill_dir, rel))
        except OSError:
            size = 0
        h.update(f"{rel}\x00{size}\n".encode("utf-8"))
    return h.hexdigest()[:16]

def read_skill_version_text(text: str) -> str:
    m = re.match(r"^\s*---\s*\n(.*?)\n---\s*(?:\n|$)", text or "", re.S)
    body = m.group(1) if m else (text or "")
    vm = re.search(r"(?m)^\s*version\s*:\s*['\"]?([^'\"\s]+)", body)
    return vm.group(1).strip() if vm else ""

def read_skill_version(skill_dir: str) -> str:
    skill_md = os.path.join(skill_dir or "", "SKILL.md")
    try:
        with open(skill_md, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except Exception:
        return ""
    return read_skill_version_text(text)

def _semver_tuple(version: str) -> tuple:
    m = _SEMVER_RE.match((version or "").strip())
    if not m:
        return ()
    return tuple(int(x) for x in m.groups())

def resolve_baseline_dir(skill_name: str) -> str:
    try:
        from src.kernel.config import resolve_official_skill_path
        p = resolve_official_skill_path(skill_name or "")
        return os.path.dirname(p) if p else ""
    except Exception:
        return ""

def _version_kind(pkg_version: str, base_version: str, has_file_diff: bool) -> str:
    pkg_t, base_t = _semver_tuple(pkg_version), _semver_tuple(base_version)
    if pkg_t and base_t:
        if pkg_t > base_t:
            return "baseline_lag"
        if pkg_t < base_t:
            return "stale_package"
    return "content_mismatch" if has_file_diff else ""

def compute_skill_drift(skill_dir: str, baseline_dir: str) -> dict:
    pkg_manifest = collect_manifest(skill_dir)
    pkg_version = read_skill_version(skill_dir)
    if not baseline_dir or not os.path.isdir(baseline_dir):
        return {"baseline_available": False, "extra": [], "missing": [],
                "version": {"package": pkg_version or "unknown",
                            "baseline": "unavailable",
                            "kind": "baseline_unavailable"}}
    base_manifest = collect_manifest(baseline_dir)
    extra = sorted(set(pkg_manifest) - set(base_manifest))
    missing = sorted(set(base_manifest) - set(pkg_manifest))
    base_version = read_skill_version(baseline_dir)
    kind = _version_kind(pkg_version, base_version, bool(extra or missing))
    return {"baseline_available": True, "extra": extra, "missing": missing,
            "version": {"package": pkg_version or "unknown",
                        "baseline": base_version or "unknown",
                        "kind": kind}}

def drift_blocks(drift: dict, scope: str) -> bool:
    if (scope or "") != "official" or not isinstance(drift, dict):
        return False
    if not drift.get("baseline_available"):
        return False
    kind = (drift.get("version") or {}).get("kind") or ""
    return kind in ("stale_package", "content_mismatch")

def drift_summary(drift: dict) -> str:
    if not isinstance(drift, dict) or not drift.get("baseline_available"):
        return "baseline_unavailable"
    ver = drift.get("version") or {}
    return (f"extra={drift.get('extra') or []} missing={drift.get('missing') or []} "
            f"package={ver.get('package')} baseline={ver.get('baseline')} "
            f"kind={ver.get('kind') or 'none'}")


def _taskbook_skill_path_candidates(skill_name: str, agent_type: str = "",
                                    skill_path: str = "") -> list:
    name = str(skill_name or "").strip()
    if not name:
        return []
    out: list = []

    def _add(p: str) -> None:
        p = str(p or "").strip().strip("/")
        if not p:
            return
        if not p.endswith("/SKILL.md") and p.rsplit("/", 1)[-1] != "SKILL.md":
            p = f"{p}/SKILL.md"
        if p not in out:
            out.append(p)

    sp = str(skill_path or "").strip().strip("/")
    if sp:
        _add(sp if sp.endswith("SKILL.md") else f"{sp}/SKILL.md")
    at = str(agent_type or "").strip().strip("/")
    for base in (".grape/skills", "skills", ".skills"):
        if at:
            _add(f"{base}/{at}/{name}/SKILL.md")
        _add(f"{base}/{name}/SKILL.md")
    return out

def _default_taskbook_fetch(repo_key: str, path: str, ref: str) -> str:
    try:
        from src.domains.runtime.vcs.api_client import create_client
        data = create_client(repo_key).get_file(path, ref=ref or "") or {}
        return str(data.get("content") or "")
    except Exception as e:  # noqa: BLE001 - 读取失败 = 基线不可用，不阻断
        _log.warning(f"[skill] taskbook baseline fetch failed repo={repo_key} "
                     f"ref={ref or '-'} path={path}: {e}")
        return ""

def resolve_taskbook_skill_baseline(skill_name: str, repo_key: str = "",
                                    branch: str = "", agent_type: str = "",
                                    skill_path: str = "", fetch_file=None) -> dict:
    repo = str(repo_key or "").strip()
    result = {
        "available": False, "source": TASKBOOK_BASELINE_SOURCE,
        "reason": "", "repo_key": repo, "branch": str(branch or "").strip(),
        "path": "", "version": "unknown", "content": "",
    }
    if not repo:
        result["reason"] = "taskbook_repo_unavailable"
        return result
    if not str(skill_name or "").strip():
        result["reason"] = "taskbook_skill_name_empty"
        return result
    _fetch = fetch_file or _default_taskbook_fetch
    last_err = ""
    for path in _taskbook_skill_path_candidates(
            skill_name, agent_type=agent_type, skill_path=skill_path):
        try:
            content = _fetch(repo, path, result["branch"])
        except Exception as e:  # noqa: BLE001 - 可注入 fetch 异常同样视为不可用
            last_err = f"{type(e).__name__}: {e}"
            continue
        if not content:
            continue
        result.update({
            "available": True, "reason": "taskbook_baseline_resolved",
            "path": path, "content": content,
            "version": read_skill_version_text(content) or "unknown",
        })
        return result
    result["reason"] = ("taskbook_baseline_not_found"
                        + (f": {last_err}" if last_err else ""))
    return result

def _version_equal(pkg_version: str, base_version: str) -> bool:
    pkg, base = str(pkg_version or "").strip(), str(base_version or "").strip()
    if not pkg or not base:
        return False
    pt, bt = _semver_tuple(pkg), _semver_tuple(base)
    if pt and bt:
        return pt == bt
    return pkg == base

def _digest_skill_text(text: str) -> str:
    raw = str(text or "")
    if not raw.strip():
        return ""
    norm = "\n".join(
        line.rstrip() for line in raw.replace("\r\n", "\n").split("\n")).rstrip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

def _read_skill_text(skill_dir: str, skill_name: str) -> str:
    d = os.path.join(skill_dir, skill_name) if skill_name else (skill_dir or "")
    p = os.path.join(d, "SKILL.md")
    try:
        with open(p, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""

def build_taskbook_version_check(skill_dir: str, skill_name: str,
                                 baseline: dict | None) -> dict:
    base = baseline if isinstance(baseline, dict) else {}
    d = os.path.join(skill_dir, skill_name) if skill_name else (skill_dir or "")
    pkg_version = read_skill_version(d) or "unknown"
    base_version = str(base.get("version") or "unknown")
    check = {
        "source": TASKBOOK_BASELINE_SOURCE,
        "available": bool(base.get("available")),
        "fork": False,
        "package": pkg_version,
        "baseline": base_version,
        "package_digest": "",
        "baseline_digest": "",
        "kind": "baseline_unavailable",
        "repo_key": str(base.get("repo_key") or ""),
        "branch": str(base.get("branch") or ""),
        "path": str(base.get("path") or ""),
        "reason": "",
    }
    if not check["available"]:
        check["reason"] = str(base.get("reason") or "taskbook_repo_unavailable")
        return check
    if pkg_version == "unknown" or base_version == "unknown":
        check["kind"] = "version_unknown"
        check["reason"] = "skill version unparsable on one side; not blocking"
        return check
    loc = f"{check['repo_key']}@{check['branch'] or '-'}:{check['path'] or '-'}"
    aligned = _version_equal(pkg_version, base_version)
    if aligned:
        pkg_digest = _digest_skill_text(_read_skill_text(skill_dir, skill_name))
        base_digest = _digest_skill_text(str(base.get("content") or ""))
        check["package_digest"] = pkg_digest
        check["baseline_digest"] = base_digest
        if pkg_digest and base_digest and pkg_digest != base_digest:
            check["fork"] = True
            check["kind"] = "content_fork"
            check["reason"] = (
                f"skill content fork: version={pkg_version} matches but digest differs "
                f"package={pkg_digest} baseline={base_digest} "
                f"(source={TASKBOOK_BASELINE_SOURCE} {loc}); refusing execution to "
                f"prevent contract divergence (Issue #6209)")
            return check
        check["kind"] = "aligned"
        check["reason"] = "materialized snapshot matches task-book in-repo baseline"
        return check
    check["fork"] = True
    check["kind"] = "version_fork"
    check["reason"] = (
        f"skill version fork: materialized snapshot={pkg_version} "
        f"(source=registered) vs task-book in-repo baseline={base_version} "
        f"(source={TASKBOOK_BASELINE_SOURCE} {loc}); refusing execution to "
        f"prevent contract divergence (Issue #6209)")
    return check

def evaluate_taskbook_version(skill_dir: str, skill_name: str, repo_key: str = "",
                              branch: str = "", agent_type: str = "",
                              skill_path: str = "", fetch_file=None) -> tuple:
    try:
        base = resolve_taskbook_skill_baseline(
            skill_name, repo_key=repo_key, branch=branch, agent_type=agent_type,
            skill_path=skill_path, fetch_file=fetch_file)
    except Exception as e:  # noqa: BLE001 - 解析失败不得阻断主链路
        base = {"available": False, "source": TASKBOOK_BASELINE_SOURCE,
                "reason": f"taskbook baseline resolve failed: {e}",
                "repo_key": repo_key, "branch": branch, "path": "",
                "version": "unknown", "content": ""}
    try:
        check = build_taskbook_version_check(skill_dir, skill_name, base)
    except Exception as e:  # noqa: BLE001 - 比对失败不得阻断主链路
        check = {"source": TASKBOOK_BASELINE_SOURCE, "available": False,
                 "fork": False, "kind": "check_error",
                 "package": "unknown", "baseline": "unknown",
                 "repo_key": repo_key, "branch": branch, "path": "",
                 "reason": f"taskbook version check failed: {e}"}
    return base, check

def build_skill_source(skill_dir: str, skill_name: str, skill_id: int = 0,
                       scope: str = "", skill_type: str = "") -> dict:
    d = os.path.join(skill_dir, skill_name) if skill_name else skill_dir
    return {"skill_id": int(skill_id or 0), "scope": scope or "unknown",
            "type": skill_type or "", "version": read_skill_version(d) or "unknown",
            "digest": package_digest(d)}

def build_skill_drift_and_source(skill_dir: str, skill_name: str, skill_id: int = 0,
                                 scope: str = "", skill_type: str = "",
                                 baseline_dir: str = "") -> dict:
    d = os.path.join(skill_dir, skill_name) if skill_name else skill_dir
    base = baseline_dir if baseline_dir else resolve_baseline_dir(skill_name)
    return {
        "drift": compute_skill_drift(d, base),
        "source": build_skill_source(d, "", skill_id, scope, skill_type),
    }

def _apply_baseline_check(skill_dir: str, skill_name: str, baseline_dir, scope: str,
                          meta: dict | None) -> tuple:
    if baseline_dir is None and not scope:
        return True, ""
    base = baseline_dir if baseline_dir else resolve_baseline_dir(skill_name)
    drift = compute_skill_drift(skill_dir, base)
    if isinstance(meta, dict):
        meta.setdefault("drift", drift)
    if drift_blocks(drift, scope):
        return False, f"baseline drift blocked (scope={scope}): {drift_summary(drift)}"
    if scope in ("user", "repo") and drift.get("baseline_available"):
        kind = (drift.get("version") or {}).get("kind") or ""
        if drift.get("extra") or drift.get("missing") or kind == "content_mismatch":
            _log.warning(f"[skill] baseline drift (non-blocking, scope={scope}) "
                         f"skill={skill_name}: {drift_summary(drift)}")
    return True, ""

def _meta_drift(meta, skill_name: str, kind: str):
    if not isinstance(meta, dict):
        return None
    if kind == "zip":
        return ((meta.get("skills") or {}).get(skill_name) or {}).get("drift")
    return meta.get("drift")

def _finalize_skill_result(result: dict, skills_root: str, skill_name: str,
                           skill_id: int, scope: str, skill_type: str,
                           baseline_dir, meta, kind: str) -> dict:
    _skill_path = os.path.join(skills_root, skill_name) if skill_name else skills_root
    _enabled = baseline_dir is not None
    _drift = _meta_drift(meta, skill_name, kind) if _enabled else None
    if _drift is not None:
        result["drift"] = _drift
        result["source"] = build_skill_source(_skill_path, "", skill_id, scope, skill_type)
    elif _enabled:
        result.update(build_skill_drift_and_source(
            skills_root, skill_name, skill_id, scope, skill_type, baseline_dir))
    else:
        result["source"] = build_skill_source(_skill_path, "", skill_id, scope, skill_type)
        result["drift"] = None
    return result

try:
    from src.kernel.config import log as _log
except Exception:  # pragma: no cover
    import logging as _logging

    _log = _logging.getLogger(__name__)

# Issue #1635：物化包与仓库基线的双向漂移校验。
MANIFEST_EXCLUDE_NAMES = {FALLBACK_FILENAME}

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")
