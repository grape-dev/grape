import asyncio
import hashlib
import json
import logging
import os
import shutil
import zipfile

from src.kernel.config import SKILLS_DIR, CONFIG_DIR, log, resolve_official_skill_path
from src.kernel.startup_metrics import record_startup_degraded

logger = logging.getLogger(__name__)
_bg_tasks: set[asyncio.Task] = set()

#: Issue #3798：轮级未命中聚合告警的样例技能上限（与 #3796 scene_sync 同口径）。
_UNRESOLVED_SAMPLE_LIMIT = 3

# Issue #3742：外层 `skill_sync` 锁 TTL 单点来源——worker 的 CM、续期默认值与
# 周期超时阈值（ttl/2）全部由此派生，避免 1800/900 硬编码各自漂移。
SKILL_SYNC_LOCK_TTL = int(os.environ.get("SKILL_SYNC_LOCK_TTL", "600"))

_UTF8_BOM = b"\xef\xbb\xbf"
_BOM_TEXT_EXTS = {".md", ".markdown", ".txt", ".yaml", ".yml", ".json"}


def _strip_utf8_bom(data: bytes) -> bytes:
    while data.startswith(_UTF8_BOM):
        data = data[len(_UTF8_BOM):]
    return data


def _is_bom_text_file(name: str) -> bool:
    base = os.path.basename(name).lower()
    return base == "skill.md" or os.path.splitext(base)[1] in _BOM_TEXT_EXTS


def _normalize_skill_dir_bom(skill_dir: str) -> int:
    if not os.path.isdir(skill_dir):
        return 0
    changed = 0
    for root, dirs, files in os.walk(skill_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", "__MACOSX", ".git"))
        for name in sorted(files):
            if not _is_bom_text_file(name):
                continue
            path = os.path.join(root, name)
            try:
                with open(path, "rb") as fp:
                    data = fp.read()
                stripped = _strip_utf8_bom(data)
                if stripped == data:
                    continue
                with open(path, "wb") as fp:
                    fp.write(stripped)
                changed += 1
            except OSError as exc:
                logger.warning(f"skill sync: strip BOM failed for {path}: {exc}")
    return changed


def _compute_skill_hash(skill_dir: str, skip_refs=()) -> str:
    if not os.path.isdir(skill_dir):
        return ""
    _skip = {_norm_rel(r) for r in (skip_refs or ())}
    h = hashlib.sha256()
    for root, dirs, files in os.walk(skill_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", "__MACOSX", ".git"))
        for f in sorted(files):
            rel = os.path.relpath(os.path.join(root, f), skill_dir)
            if _norm_rel(rel) in _skip:
                continue
            h.update(rel.encode())
            try:
                with open(os.path.join(root, f), "rb") as fp:
                    data = fp.read()
                if _is_bom_text_file(f):
                    data = _strip_utf8_bom(data)
                h.update(data)
            except Exception:
                pass
    return h.hexdigest()


def _norm_rel(rel: str) -> str:
    """相对路径归一：分隔符统一为 `/`，去掉单个前导 `./`（不能用 lstrip：那是字符集剥离）。"""
    rel = str(rel or "").replace("\\", "/")
    return rel[2:] if rel.startswith("./") else rel


def _inside(root: str, path: str) -> bool:
    """path 是否仍在 root 之内（防引用穿越把文件写出技能目录/读出仓库根）。"""
    try:
        return os.path.commonpath([os.path.abspath(root), os.path.abspath(path)]) == os.path.abspath(root)
    except ValueError:
        return False


def _safe_ref(ref: str) -> str:
    """归一并校验 SKILL.md 里引用的相对路径；非法（`..`/绝对路径/不在 references/ 下）返回空串。

    物化层对同一份引用是 fail-closed（`_normalize_rel_path` 拒绝 `..`），回填层是写盘动作，
    必须复用同一标准，不能把 SKILL.md 的字符当可信路径。
    """
    try:
        from src.domains.runtime.engine.skill_materialize import _normalize_rel_path
        norm = _norm_rel(_normalize_rel_path(_norm_rel(ref)))
    except Exception:
        return ""
    return norm if norm.startswith("references/") else ""


def _cited_refs(skill_dir: str) -> list:
    """SKILL.md 正文里引用到的 references/ 相对路径（已归一；非法引用直接丢弃）。"""
    from src.domains.runtime.engine.skill_materialize import parse_skill_md_references
    md = os.path.join(skill_dir, "SKILL.md")
    if not os.path.isfile(md):
        return []
    refs = []
    for ref in parse_skill_md_references(md):
        norm = _safe_ref(ref)
        if norm and norm not in refs:
            refs.append(norm)
    return refs


def _backfilled_refs(skill_dir: str, repo_root: str, baseline_dir: str = "") -> frozenset:
    """本轮回填产物：本地存在、基线目录没有、且与仓库根同路径文件字节一致。

    三个条件缺一不可——`baseline_dir`（目录同步的远端源）也有该文件，说明它是技能自带的
    合法副本，必须继续参与哈希；否则两侧哈希口径不对称（远端计入、本地剔除），该技能每轮
    都被判内容有变而整目录重拷。仓库根片段更新后本地副本不再一致，也自动退出该集合。
    """
    if not (repo_root and os.path.isdir(skill_dir)):
        return frozenset()
    out = set()
    for ref in _cited_refs(skill_dir):
        local = os.path.join(skill_dir, ref)
        canon = os.path.join(repo_root, ref)
        if baseline_dir and os.path.exists(os.path.join(baseline_dir, ref)):
            continue
        if not (os.path.isfile(local) and os.path.isfile(canon)):
            continue
        try:
            if os.path.getsize(local) != os.path.getsize(canon):
                continue
            with open(local, "rb") as a, open(canon, "rb") as b:
                if a.read() == b.read():
                    out.add(ref)
        except OSError as exc:  # 读失败按“非回填产物”处理，继续比对其它引用
            logger.debug(f"skill sync: compare repo ref {ref} for {skill_dir} failed: {exc}")
    return frozenset(out)


def _backfill_refs_into(skill_dir: str, repo_root: str) -> int:
    """把 SKILL.md 引用、仓库根存在、技能目录缺失的共享片段回填进技能目录。

    grape-skills 允许技能的 SKILL.md 直接引用仓库根 `references/<name>` 的公共片段
    （临时目录 snippet、公共 runbook 等）。这种引用不属于任何技能目录，目录同步与
    OBS 打包都不会带上它；而物化校验要求被引用的文件必须在包内，缺一个就整包回滚、
    技能等于没注入。判定按「SKILL.md 引用清单 + 仓库根是否存在」进行，不在代码里维护
    文件名名单：仓库新增共享片段不需要改平台代码。
    """
    if not (repo_root and os.path.isdir(skill_dir)):
        return 0
    filled = 0
    for ref in _cited_refs(skill_dir):
        src = os.path.join(repo_root, ref)
        dst = os.path.join(skill_dir, ref)
        if not _inside(repo_root, src) or not _inside(skill_dir, dst):
            logger.warning(f"skill sync: out-of-tree repo ref skipped: {ref}")
            continue
        if os.path.exists(dst) or not os.path.isfile(src):
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            filled += 1
            logger.info(f"skill sync: backfilled repo ref {ref} into {os.path.basename(skill_dir)}")
        except OSError as exc:
            logger.warning(f"skill sync: backfill {ref} into {skill_dir} failed: {exc}")
    return filled


def _pack_skill_zip(skill_dir: str) -> bytes:
    import io as _io
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(skill_dir):
            dirs[:] = [d for d in dirs if d not in ("__MACOSX", ".git", "__pycache__")]
            for f in files:
                full = os.path.join(root, f)
                rel = os.path.relpath(full, os.path.dirname(skill_dir)).replace(os.sep, "/")
                zf.write(full, rel)
    buf.seek(0)
    return buf.getvalue()


def _resolve_skill_category(info: dict, dict_map: dict) -> tuple[int, int]:
    from src.kernel.category import resolve_category_slugs  # noqa: PLC0415
    return resolve_category_slugs(info, dict_map, logger=logger, label="skill_sync")


def _record_unresolved(sink: dict, slug: str, skill_name: str) -> None:
    entry = sink.setdefault(slug, {"count": 0, "skills": []})
    entry["count"] += 1
    if skill_name and skill_name not in entry["skills"] \
            and len(entry["skills"]) < _UNRESOLVED_SAMPLE_LIMIT:
        entry["skills"].append(skill_name)


def _log_unresolved_misses(miss_sink: dict) -> None:
    if not miss_sink:
        return
    parts = []
    for slug in sorted(miss_sink):
        entry = miss_sink[slug]
        samples = ", ".join(entry["skills"])
        parts.append(f"'{slug}'×{entry['count']} skills"
                     + (f" (e.g. {samples})" if samples else ""))
    logger.warning(
        f"skill sync: {len(miss_sink)} sub_scene slug(s) unresolved in skill_category "
        f"this round, category_id stays 0 (aggregated per round): " + "; ".join(parts))


def _load_skill_category_map() -> dict[str, int]:
    try:
        from src.domains.mgmt import public as _mgmt_public_cat  # noqa: PLC0415
        cat_map = _mgmt_public_cat.skill_category_active_map() or {}
    except Exception as exc:  # noqa: BLE001 - 分类不可用只降级为 category_id=0（与原实现同口径）
        logger.error("skill sync: skill_category dictionary read failed, category_id "
                     f"falls back to 0 this round (reason: {exc})")
        record_startup_degraded("skill_category", "read_failed")
        return {}
    if not cat_map:
        logger.error("skill sync: skill_category dictionary is empty (no active row), "
                     "category_id falls back to 0 this round — check the mgmt-domain "
                     "skill_category seed / is_active state")
        record_startup_degraded("skill_category", "empty")
        return {}
    return cat_map


def _sync_skills_to_db(data: dict) -> int:
    from src.kernel.owner_db import db_pair as _db_pair

    # skill 表归 runtime 域：本函数既可能在 worker（runtime）进程执行，也可能被
    # mgmt 进程的定时器调用（三库拓扑下进程主库里没有 skill 表 → 1146）。
    # db_pair 按域解析连接，单库拓扑回落进程库，行为不变。
    _db, _db_lock = _db_pair("runtime")

    count = 0
    # Issue #3798：未命中 slug 的轮级聚合 sink（循环内只进 sink + DEBUG，轮末 ≤1 条 WARNING）
    miss_sink: dict = {}
    with _db_lock:
        c = _db.cursor()
        # 构建 slug → category_id 缓存（skill_category 归 mgmt：取映射走 owner 域 public，
        # 本域只留 skill 表的 SQL。原语句 `WHERE is_active=1` 的口径由原语保留）。
        # 字典不可用/为空 → 每轮 1 条 ERROR + 启动降级打点（Issue #3798，不再静默）
        from src.domains.runtime.migrations.skill_category_cutover import OFFICIAL_SKILL_L2_MAP
        from src.kernel.category import lookup_slug

        official_categories = dict(OFFICIAL_SKILL_L2_MAP)
        cat_map = _load_skill_category_map()
        dict_map = {}
        try:
            from src.domains.mgmt import public as _mgmt_public_dict  # noqa: PLC0415
            dict_map = _mgmt_public_dict.category_dict_active_map("skill")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"category_dict map unavailable, keep existing category: {exc}")
        from src.kernel.tags import MAX_TAGS, encode_tags, merge_tags  # noqa: PLC0415
        for skill_name, info in data.items():
            try:
                # Issue #3855：源名称 = SKILL.md/清单 name，仅作展示兜底。
                source_display = str(info.get("name") or skill_name).strip() or skill_name
                description = info.get("description", "")
                agent_type = info.get("agent_type", "")
                skill_path_val = info.get("path", skill_name)
                sub_scene = info.get("sub_scene", "")
                category_id = cat_map.get(sub_scene, 0)
                new_l1, new_l2 = _resolve_skill_category(info, dict_map)
                if not new_l1 and skill_name in official_categories:
                    new_l1, new_l2 = lookup_slug(dict_map, official_categories[skill_name])
                if new_l2:
                    category_id = 0
                elif sub_scene and category_id == 0:
                    # Issue #3798：逐技能明细降 DEBUG 并进轮级 sink（轮末 1 条聚合 WARNING）
                    _record_unresolved(miss_sink, sub_scene, skill_name)
                    logger.debug(f"skill sync: skill '{skill_name}' sub_scene='{sub_scene}' "
                                 "unresolved in skill_category (aggregated per round)")
                raw_tags = info.get("tags")
                if isinstance(raw_tags, str):
                    raw_tags = [t for t in raw_tags.replace("，", ",").split(",") if t.strip()]
                tag_items = [{"name": str(t).strip(), "source": "auto"}
                             for t in (raw_tags or []) if str(t).strip()]
                tags_json = (encode_tags(tag_items, limit=MAX_TAGS)
                             if "tags" in info else None)

                row = c.execute(
                    "SELECT display_name, description, agent_type, skill_path, file_path, sub_scene, category_id, cat_l1_id, cat_l2_id, tags FROM skill WHERE skill_name=? AND scope='official'",
                    (skill_name,)
                ).fetchone()
                if row:
                    (old_display, old_desc, old_agent, old_path, old_fp, old_sub,
                     old_cat, old_l1, old_l2, old_tags) = row
                    # Issue #3855：已录入且非空的显示名称不被源名称覆盖；仅空值回填源名称。
                    # 官方技能改名人编辑后，30 分钟同步不得回退为 SKILL.md name。
                    # 存量非空名称原样保留（不清洗）：历史 " Name " 不能在这里被 strip 改写，
                    # 仅 None/""/纯空白视为空值回填源名称。
                    _raw_old_display = "" if old_display is None else str(old_display)
                    target_display = (source_display if not _raw_old_display.strip()
                                      else _raw_old_display)
                    # Issue #6776：官方 overview 由维护态批量脚本直写 description；同步
                    # 只做空值回填（与 display_name #3855 同口径），否则每 30 分钟同步
                    # 都会把批量生成的概述改回 skill-description.json。
                    target_desc = (old_desc if (old_desc is not None and str(old_desc).strip())
                                   else description)
                    # 一级变更时才重置二级（一级未变且来源未给二级时保留旧二级，
                    # 避免「未命中不覆盖旧值」与跨父级脏数据两种问题）。
                    # 分类归属边界（Issue #6776）：official 的 cat_l1/l2 以本同步源与
                    # skill_category_cutover 的官方映射为准，批量概览脚本写入的 official
                    # 分类会在下次同步/进程重启后被权威映射覆盖，故脚本只把分类当作
                    # 生成建议，不承诺其长期留存。
                    from src.kernel.category import sync_category_target  # noqa: PLC0415
                    l1_id, l2_id = sync_category_target(new_l1, new_l2, old_l1, old_l2)
                    # Issue #2761：只补 auto 标签，保留既有 manual 标签
                    new_tags = (encode_tags(merge_tags(old_tags, tag_items))
                                if "tags" in info else (old_tags or ""))
                    fp_nonempty = old_fp and old_fp != ""
                    changed = (old_display != target_display or old_desc != target_desc
                               or old_agent != agent_type or old_sub != sub_scene
                               or old_cat != category_id
                               or int(old_l1 or 0) != int(l1_id or 0)
                               or int(old_l2 or 0) != int(l2_id or 0)
                               or (old_tags or "") != new_tags
                               or (not fp_nonempty and old_path != skill_path_val))
                    if changed:
                        if fp_nonempty:
                            c.execute(
                                "UPDATE skill SET display_name=?, description=?, agent_type=?, sub_scene=?, category_id=?, cat_l1_id=?, cat_l2_id=?, tags=?, updated_at=datetime('now') WHERE skill_name=? AND scope='official'",
                                (target_display, target_desc, agent_type, sub_scene, category_id,
                                 l1_id, l2_id, new_tags, skill_name)
                            )
                        else:
                            c.execute(
                                "UPDATE skill SET display_name=?, description=?, agent_type=?, skill_path=?, sub_scene=?, category_id=?, cat_l1_id=?, cat_l2_id=?, tags=?, updated_at=datetime('now') WHERE skill_name=? AND scope='official'",
                                (target_display, target_desc, agent_type, skill_path_val, sub_scene,
                                 category_id, l1_id, l2_id, new_tags, skill_name)
                            )
                else:
                    c.execute(
                        "INSERT OR IGNORE INTO skill (skill_name, display_name, description, agent_type, skill_path, scope, owner_id, content_hash, sub_scene, category_id, cat_l1_id, cat_l2_id, tags) VALUES (?,?,?,?,?,'official','','',?,?,?,?,?)",
                        (skill_name, source_display, description, agent_type, skill_path_val,
                         sub_scene, category_id, new_l1, new_l2, tags_json or "")
                    )
                count += 1
            except Exception:
                logger.exception(f"sync skill '{skill_name}' to DB failed, skipping")
        _db.commit()
    # Issue #3798：轮末一次性输出未命中聚合告警（≤1 条；全部命中则不输出）
    _log_unresolved_misses(miss_sink)
    return count


async def sync_official_skills_to_obs(repo_root: str = "") -> dict:
    from src.domains.runtime.storage import get_storage, skill_key, zip_cache_put, mem_cache_invalidate
    from src.domains.mgmt.public import get_skill_content_hash, update_skill_content_hash

    json_path = os.path.join(CONFIG_DIR, "skill-description.json")
    if not os.path.exists(json_path):
        logger.warning("skill-description.json not found, skip obs sync")
        return {"added": 0, "updated": 0, "skipped": 0}

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    storage = get_storage()
    result = {"added": 0, "updated": 0, "skipped": 0}

    for skill_name, info in data.items():
        skill_path = info.get("path", skill_name)

        skill_dir = os.path.join(SKILLS_DIR, skill_path)
        if not os.path.isdir(skill_dir):
            resolved = resolve_official_skill_path(skill_name)
            if resolved:
                skill_dir = os.path.dirname(resolved)
            if not os.path.isdir(skill_dir):
                logger.debug(f"skill dir not found: {skill_name}, skip")
                continue

        # 打包前回填仓库根被引用的共享片段（与打包同一目录/同一键集，缺文件即整包回滚）
        if repo_root:
            result["shared_refs_filled"] = result.get("shared_refs_filled", 0) + \
                _backfill_refs_into(skill_dir, repo_root)

        loop = asyncio.get_running_loop()
        # Issue #3229：先做 BOM 归一化，确保 OBS zip 打包的是无 BOM 的字节流；
        # 归一化有实际改写时即使 hash 相同也重传一次，避免旧 zip 残留 BOM。
        bom_normalized = await loop.run_in_executor(None, _normalize_skill_dir_bom, skill_dir)
        current_hash = await loop.run_in_executor(None, _compute_skill_hash, skill_dir)
        if not current_hash:
            continue

        skill_id, db_hash, db_file_path = get_skill_content_hash(skill_name)

        if (db_hash == current_hash and (storage is None or db_file_path)
                and not (storage is not None and bom_normalized)):
            result["skipped"] += 1
            continue

        object_key = ""
        if storage is not None:
            object_key = skill_key(scope="official", owner="", skill_name=skill_name)
            try:
                zip_data = await loop.run_in_executor(None, _pack_skill_zip, skill_dir)
                await loop.run_in_executor(None, storage.save_bytes, object_key, zip_data)
                # 失效两级缓存：磁盘 zip 缓存用新数据覆盖（带 content_hash 供跨节点校验），内存 SKILL.md 缓存直接清除
                zip_cache_put(object_key, zip_data, current_hash, skill_id)
                mem_cache_invalidate(object_key)
                logger.info(f"uploaded skill to OBS: {skill_name} -> {object_key}")
            except Exception as e:
                logger.error(f"upload skill {skill_name} to OBS failed: {e}")
                continue

        updated = update_skill_content_hash(skill_id, current_hash, object_key)
        if updated:
            if db_hash and db_hash != current_hash:
                result["updated"] += 1
                logger.info(f"skill updated: {skill_name} (hash: {db_hash[:8]}... -> {current_hash[:8]}...)")
            elif db_hash == current_hash and not db_file_path and object_key:
                result["updated"] += 1
                logger.info(f"skill file_path synced: {skill_name} (hash unchanged, file_path was empty)")
            elif db_hash == current_hash and bom_normalized:
                result["updated"] += 1
                logger.info(f"skill re-uploaded after BOM normalization: {skill_name}")
            else:
                result["added"] += 1
                logger.info(f"skill added: {skill_name} (hash: {current_hash[:8]}...)")

    logger.info(f"obs sync done: +{result['added']} ~{result['updated']} skipped={result['skipped']}")
    return result


def _detect_stale_official_skills(repo_skill_names: set, traversal_complete: bool) -> int:
    if not traversal_complete:
        logger.warning("skill sync: DB sync incomplete, skipping stale detection this cycle")
        return 0
    try:
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("runtime")
        with db_lock:
            c = db.cursor()
            stale = [name for (_id, name) in
                     c.execute("SELECT id, skill_name FROM skill WHERE scope='official'").fetchall()
                     if name not in repo_skill_names]
    except Exception:
        logger.exception("skill sync: stale detection query failed")
        return 0
    if stale:
        logger.warning(
            f"skill sync: stale official skills (removed from repo json, "
            f"admin should deactivate manually): {', '.join(stale)}")
    return len(stale)


def seed_official_skill_if_missing(skill_name: str, display_name: str, description: str,
                                   agent_type: str, skill_path: str) -> bool:
    from src.kernel.owner_db import db_pair as _db_pair

    _db, _db_lock = _db_pair("runtime")
    try:
        with _db_lock:
            c = _db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO skill "
                "(skill_name, display_name, description, agent_type, skill_path, "
                "scope, owner_id, content_hash, sub_scene, category_id, "
                "cat_l1_id, cat_l2_id, tags) "
                "VALUES (?, ?, ?, ?, ?, 'official', '', '', '', 0, 0, 0, '')",
                (skill_name, display_name, description, agent_type, skill_path),
            )
            _db.commit()
        return True
    except Exception as exc:
        logger.warning(f"seed official skill skipped skill={skill_name}: {exc}")
        return False


#: 官方精选技能清单（单一真源，runtime 域自持）：db_setup._init_skill_featured
#: （legacy 迁移段）与本模块的时序兜底重放共用同一份，防两处清单漂移。
FEATURED_OFFICIAL_SKILLS = ["vod", "issue-advance", "implementation", "pr"]

_seed_meta_reapplied = False


def reapply_official_seed_meta() -> None:
    global _seed_meta_reapplied
    if _seed_meta_reapplied:
        return
    try:
        from src.kernel.owner_db import db_pair as _db_pair
        from src.domains.runtime import migrations_ddl as _rt_mig
        _db, _db_lock = _db_pair("runtime")
        featured_added = 0
        with _db_lock:
            c = _db.cursor()
            for skill_name in FEATURED_OFFICIAL_SKILLS:
                row = c.execute(
                    "SELECT is_featured FROM skill WHERE skill_name=? AND scope='official'",
                    (skill_name,)).fetchone()
                if row and not int(row[0] or 0):
                    c.execute(_rt_mig.UPDATE_SKILL, (skill_name,))
                    featured_added += 1
            _db.commit()
        if featured_added:
            logger.info(f"skill sync: replayed featured seed, is_featured=1 for {featured_added} officials")
        from src.domains.runtime.migrations.skill_category_cutover import cutover_official_skills
        cutover_official_skills(conn=_db)
        _seed_meta_reapplied = True
    except Exception as e:  # noqa: BLE001 - 种子重放失败不阻断同步主流程，下轮同步重试
        logger.warning(f"skill sync: official seed meta replay failed (retry next sync cycle): {e}")


def _sync_official_skill_versions(data: dict, synced_names: set | None = None) -> int:
    import re as _re
    from datetime import datetime as _dt
    from src.kernel.owner_db import db_pair as _db_pair
    from src.kernel.id_gen import uuid7_str

    synced_names = synced_names or set()
    _db, _db_lock = _db_pair("runtime")
    writes = 0
    try:
        with _db_lock:
            c = _db.cursor()
            for skill_name, info in data.items():
                try:
                    skill_path = info.get("path", skill_name)
                    if ".." in skill_path or skill_path.startswith("/"):
                        continue
                    md_path = os.path.join(SKILLS_DIR, skill_path, "SKILL.md")
                    if not os.path.isfile(md_path):
                        continue
                    with open(md_path, encoding="utf-8") as f:
                        head = f.read(_SKILL_MD_HEAD_BYTES)
                    m = _re.match(r"^---\s*\n([\s\S]*?)\n---", head)
                    if not m:
                        continue
                    md_version = ""
                    for line in m.group(1).splitlines():
                        if line.strip().startswith("version:"):
                            md_version = line.split(":", 1)[1].strip().strip('"').strip("'")
                            break
                    md_version = md_version.strip()
                    # 列宽截断提前到解析处（VARCHAR(64)）：比较与写入用同一截断值，
                    # 否则超 64 字符的版本号每轮都判「历史无此版本」重复尝试 append
                    # 并撞 UNIQUE(skill_id, version)。
                    md_version = md_version[:_VERSION_ROW_MAX]
                    if not md_version:
                        continue
                    row = c.execute(
                        "SELECT id FROM skill WHERE skill_name=? AND scope='official'",
                        (skill_name,)).fetchone()
                    if not row:
                        continue
                    skill_id = int(row[0])
                    latest = c.execute(
                        "SELECT id, version FROM grape_t_skill_version WHERE skill_id=? "
                        "ORDER BY uploaded_at DESC, id DESC LIMIT 1",
                        (skill_id,)).fetchone()
                    if not latest:
                        c.execute(
                            "INSERT INTO grape_t_skill_version (id, skill_id, version, change_note, "
                            "uploaded_at, uploaded_by) VALUES (?,?,?,?,?,?)",
                            (uuid7_str(), skill_id, md_version,
                             "官方技能同步：版本历史缺失，按 SKILL.md 补录",
                             _dt.now().strftime("%Y-%m-%d %H:%M:%S"), "skill-sync"))
                        writes += 1
                        continue
                    if (latest[1] or "").strip() == md_version:
                        if skill_name in synced_names:
                            c.execute(
                                "UPDATE grape_t_skill_version SET uploaded_at=?, uploaded_by='skill-sync' "
                                "WHERE id=?",
                                (_dt.now().strftime("%Y-%m-%d %H:%M:%S"), latest[0]))
                            writes += 1
                        continue
                    exists = c.execute(
                        "SELECT 1 FROM grape_t_skill_version WHERE skill_id=? AND version=? LIMIT 1",
                        (skill_id, md_version)).fetchone()
                    if exists:
                        continue
                    c.execute(
                        "INSERT INTO grape_t_skill_version (id, skill_id, version, change_note, "
                        "uploaded_at, uploaded_by) VALUES (?,?,?,?,?,?)",
                        (uuid7_str(), skill_id, md_version,
                         "官方技能同步：SKILL.md 版本与版本历史不一致，按 SKILL.md 补录",
                         _dt.now().strftime("%Y-%m-%d %H:%M:%S"), "skill-sync"))
                    writes += 1
                except Exception as exc:  # noqa: BLE001 - 单技能失败不影响其余
                    logger.warning(f"skill sync: version reconcile failed for {skill_name}: {exc}")
            if writes:
                _db.commit()
                logger.info(f"skill sync: official version reconcile, {writes} write(s) "
                            f"(append/refresh, history rows untouched)")
    except Exception as exc:  # noqa: BLE001 - 版本对账失败不阻断同步
        logger.warning(f"skill sync: official version reconcile failed: {exc}")
    return writes


#: 版本对账读 SKILL.md 头部的字节数：frontmatter（name/description/version 等
#: 少量字段）实测均 <1KB，4096B 覆盖含注释/扩展字段的头部且远小于正文起点；
#: 只为解析 version，截断不影响正确性。
_SKILL_MD_HEAD_BYTES = 4096


#: 版本历史行 version 列宽（grape_t_skill_version.version VARCHAR(64) 的
#: runtime 域具名引用；写入侧截断口径与此常量绑定）。
_VERSION_ROW_MAX = 64


async def sync_official_skills() -> dict:
    import time as _time
    import httpx
    from src.domains.runtime.storage.scene_sync import _download_repo_zip_with_retry, _get_sync_token

    result = {"json_merged": 0, "dirs_synced": 0, "dirs_skipped": 0, "db_synced": 0,
              "obs_added": 0, "obs_updated": 0, "obs_skipped": 0, "stale_skill": 0,
              "version_refreshed": 0, "shared_refs_filled": 0}
    _cycle_start = _time.monotonic()

    # §3.5 whole-body try/finally：唯一清理点，覆盖所有退出路径
    # （包括步骤 1-3 的 except handler 自身抛异常的情况——P45 同类 bug 的预防）。
    repo_root = None
    synced_names: set = set()

    try:
        # 1. 远程同步：下载 zip（§8.7 网络重试）→ 合并 json → 拷贝 skill 目录
        try:
            token = _get_sync_token()
            async with httpx.AsyncClient(timeout=60.0) as client:
                try:
                    repo_root = await _download_repo_zip_with_retry(client, token)
                except Exception as e:
                    logger.warning(f"skill sync: download repo zip failed: {e}")
                    repo_root = None

            if repo_root:
                remote_json_path = os.path.join(repo_root, "skill-description.json")
                if os.path.exists(remote_json_path):
                    with open(remote_json_path, "r", encoding="utf-8") as f:
                        remote_data = json.load(f)

                    # 合并到本地 json（远程覆盖本地，本地自定义保留）
                    local_json_path = os.path.join(CONFIG_DIR, "skill-description.json")
                    local_data = {}
                    if os.path.exists(local_json_path):
                        with open(local_json_path, "r", encoding="utf-8") as f:
                            local_data = json.load(f)

                    merged = dict(local_data)
                    for skill_name, info in remote_data.items():
                        if skill_name not in merged or merged[skill_name] != info:
                            merged[skill_name] = info
                            result["json_merged"] += 1

                    if result["json_merged"] > 0:
                        tmp_path = local_json_path + ".tmp"
                        with open(tmp_path, "w", encoding="utf-8") as f:
                            json.dump(merged, f, ensure_ascii=False, indent=2)
                        os.replace(tmp_path, local_json_path)
                        logger.info(f"skill sync: merged {result['json_merged']} skills into local json")
                else:
                    remote_data = {}
                    logger.warning("skill sync: skill-description.json not found in zip")

                from src.kernel.lock import acquire_lock, release_lock, renew_lock
                _LOCK_KEY = "skill_remote_sync"
                _LOCK_TTL = 300
                if not acquire_lock(_LOCK_KEY, ttl=_LOCK_TTL):
                    logger.info("skill sync: lock contention, skip directory sync")
                else:
                    try:
                        remote_skills_dir = os.path.join(repo_root, "skills")
                        if os.path.isdir(remote_skills_dir) and remote_data:
                            for skill_name, info in remote_data.items():
                                if not renew_lock(_LOCK_KEY, ttl=_LOCK_TTL):
                                    logger.warning("skill sync: lock lost during directory sync, aborting")
                                    break
                                skill_path = info.get("path", skill_name)
                                if ".." in skill_path or skill_path.startswith("/"):
                                    logger.warning(f"skill sync: skip unsafe path '{skill_path}' for {skill_name}")
                                    continue
                                remote_skill_dir = os.path.join(remote_skills_dir, skill_path)
                                if not os.path.isdir(remote_skill_dir):
                                    continue
                                local_skill_dir = os.path.join(SKILLS_DIR, skill_path)
                                remote_hash = _compute_skill_hash(remote_skill_dir)
                                if not remote_hash:
                                    continue
                                # 已按仓库根回填的片段不参与目录比对：远端天然没有它，
                                # 本地回填后也不该被判为“内容有变”而反复重拷。
                                _skip_refs = _backfilled_refs(local_skill_dir, repo_root, remote_skill_dir)
                                remote_hash = _compute_skill_hash(remote_skill_dir, _skip_refs)
                                local_hash = _compute_skill_hash(local_skill_dir, _skip_refs)
                                if remote_hash == local_hash:
                                    if _normalize_skill_dir_bom(local_skill_dir):
                                        logger.info(f"skill sync: normalized BOM in local dir {skill_name}")
                                    result["dirs_skipped"] += 1
                                    continue
                                if os.path.isdir(local_skill_dir):
                                    shutil.rmtree(local_skill_dir, ignore_errors=True)
                                os.makedirs(os.path.dirname(local_skill_dir), exist_ok=True)
                                shutil.copytree(remote_skill_dir, local_skill_dir, dirs_exist_ok=True)
                                _normalize_skill_dir_bom(local_skill_dir)
                                result["dirs_synced"] += 1
                                synced_names.add(skill_name)
                                logger.info(f"skill sync: synced directory {skill_name}")
                    finally:
                        release_lock(_LOCK_KEY)

                # 清理过期锁
                from src.kernel.lock import cleanup_expired_locks
                cleanup_expired_locks()

                logger.info(
                    f"skill sync: remote done json_merged={result['json_merged']}, "
                    f"dirs_synced={result['dirs_synced']}, dirs_skipped={result['dirs_skipped']}"
                )
        except Exception as e:
            logger.exception(f"skill sync: remote sync failed: {e}")

        # 2. DB 同步：读本地 json → _sync_skills_to_db → P46.4 stale 检测（只读）
        #    Issue #3742：写 DB 前先续期外层锁；续不上 → 中止本轮剩余步骤
        #    （锁被其它实例接管后仍写 DB 就是双实例并发写）。
        outer_lock_held = await _renew_stage_lock("DB sync step")
        db_sync_complete = False
        if outer_lock_held:
            try:
                json_path = os.path.join(CONFIG_DIR, "skill-description.json")
                if os.path.exists(json_path):
                    with open(json_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    result["db_synced"] = _sync_skills_to_db(data)
                    db_sync_complete = True
                    # 新库时序兜底：官方技能刚入库，重放被迁移时序空转掉的
                    # 精选/分类种子（幂等、每进程一次、失败不阻断）。
                    reapply_official_seed_meta()
                    # 版本对账：SKILL.md version 与版本历史最新不一致 → 按
                    # SKILL.md 补录；版本未变但内容本轮有更新 → 原地刷新最新行
                    # 时间戳（append/refresh 均不覆盖历史旧行）。
                    result["version_refreshed"] = _sync_official_skill_versions(data, synced_names)
                    # P46.4：以合并后 json 键集为准只读检测（铁律 1.0：零 DB 写）
                    result["stale_skill"] = _detect_stale_official_skills(set(data.keys()), db_sync_complete)
            except Exception as e:
                logger.exception(f"skill sync: DB sync failed: {e}")

        # 3. OBS 同步：算 hash → 打包 → 上传
        #    Issue #3742（QA Required）：上传前续期外层锁，避免长阶段（打包/上传）中途
        #    自然过期被接管；续期失败（含异常分支）→ INFO + 中止本轮 OBS 与场景步骤，
        #    否则锁已被其它实例接管仍会上传 OBS，与「单实例独占同步」目标冲突。
        if outer_lock_held:
            outer_lock_held = await _renew_stage_lock("OBS step")
        if outer_lock_held:
            try:
                obs_result = await sync_official_skills_to_obs(repo_root or "")
                result["obs_added"] = obs_result.get("added", 0)
                result["obs_updated"] = obs_result.get("updated", 0)
                result["shared_refs_filled"] = obs_result.get("shared_refs_filled", 0)
                result["obs_skipped"] = obs_result.get("skipped", 0)
            except Exception as e:
                logger.exception(f"skill sync: OBS sync failed: {e}")

        # 4. R31 串行场景同步：skill 表已就绪，复用已下载的 repo_root。
        #    §6.3 外层锁续期（to_thread 卸载）：锁被抢 → 中止本轮剩余步骤。
        #    §8.8 滚动升级避让：非阻塞试探旧 scene_sync 锁，抢不到=旧实例在跑 → 跳过本轮场景步骤。
        try:
            from src.kernel.lock import acquire_lock as _al, release_lock as _rl
            from src.domains.runtime.storage.scene_sync import sync_official_scenes
            if outer_lock_held:
                outer_lock_held = await _renew_stage_lock("scene step")
            if outer_lock_held:
                scene_lock = await asyncio.to_thread(_al, "scene_sync", 300)
                if not scene_lock:
                    logger.warning("skill sync: legacy scene_sync lock held, skipping scene step this cycle")
                else:
                    try:
                        await sync_official_scenes(repo_root=repo_root)
                    finally:
                        await asyncio.to_thread(_rl, "scene_sync")
        except Exception as e:
            logger.exception(f"skill sync: scene sync failed: {e}")

    finally:
        # §3.5 唯一清理点（含父目录，P45/§4.5 统一形式）——任何退出路径都执行
        if repo_root:
            shutil.rmtree(os.path.dirname(repo_root), ignore_errors=True)
        # §6.3 超时观测：周期 > TTL/2（由 SKILL_SYNC_LOCK_TTL 派生）提前 ERROR 告警。
        #   监控关键字稳定为 `skill sync: cycle exceeded`，具体秒数随 TTL 派生
        #   （默认 TTL=600 → 阈值 300s），告警规则请按关键字匹配而非秒数。
        _elapsed = _time.monotonic() - _cycle_start
        _threshold = SKILL_SYNC_LOCK_TTL / 2
        if _elapsed > _threshold:
            logger.error(f"skill sync: cycle exceeded {_threshold:.0f}s ({_elapsed:.0f}s), "
                         f"check TTL adjustment ({SKILL_SYNC_LOCK_TTL}s) or stuck-cycle causes")

    return result


async def _skill_sync_worker(interval: float = 1800.0):
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock
    _consecutive_failures = 0
    while True:
        try:
            async with run_with_distributed_lock("skill_sync", ttl=SKILL_SYNC_LOCK_TTL) as acquired:
                if acquired:
                    await sync_official_skills()
                else:
                    logger.debug("skill sync: skipped, another instance holds the lock")
            _consecutive_failures = 0
        except asyncio.CancelledError:
            logger.info("skill sync worker cancelled")
            raise
        except Exception:
            _consecutive_failures += 1
            if _consecutive_failures >= 3:
                logger.error(f"skill sync: {_consecutive_failures} consecutive failed cycles")
                logger.exception("skill sync run failed")
            else:
                logger.exception("skill sync run failed")
        await asyncio.sleep(interval)


async def _ensure_outer_lock(ttl: int = SKILL_SYNC_LOCK_TTL, stage: str = "scene step") -> bool:
    from src.kernel.lock import acquire_lock as _al, renew_lock as _rn

    try:
        if await asyncio.to_thread(_rn, "skill_sync", ttl):
            return True
        if await asyncio.to_thread(_al, "skill_sync", ttl):
            logger.warning(f"skill sync: outer lock re-acquired before {stage} (lock row was dropped)")
            return True
        logger.info(f"skill sync: outer lock lost before {stage}, skipped by another instance")
        return False
    except Exception:
        logger.exception("skill sync: outer lock renew/re-acquire failed with error")
        return False


async def _renew_stage_lock(stage: str) -> bool:
    if await _ensure_outer_lock(stage=stage):
        return True
    logger.info(f"skill sync: aborting remaining steps this cycle, outer lock lost before {stage}")
    return False


_scheduler_task: "asyncio.Task | None" = None


def start_skill_sync_scheduler():
    global _scheduler_task
    if _scheduler_task is not None and not _scheduler_task.done():
        log.info("skill sync scheduler already running, skip duplicate start")
        return
    interval = max(float(os.environ.get("SKILL_SYNC_INTERVAL", "1800")), 60)
    _scheduler_task = asyncio.create_task(_skill_sync_worker(interval), name="skill-sync")
    _bg_tasks.add(_scheduler_task)
    _scheduler_task.add_done_callback(_bg_tasks.discard)
    log.info(f"skill sync scheduler started (interval={interval}s)")


async def stop_skill_sync_scheduler():
    global _scheduler_task
    for t in _bg_tasks:
        t.cancel()
    await asyncio.gather(*_bg_tasks, return_exceptions=True)
    _scheduler_task = None
    log.info("skill sync scheduler stopped")
