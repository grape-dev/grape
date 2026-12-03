"""官方技能同步模块。

职责：
1. 远程同步：从 grape-skills 仓库下载 zip → 合并 skill-description.json → 同步 skill 文件目录 → DB 同步
2. OBS 同步：扫描本地 skills/<agent_type>/<skill>/ 目录，计算 content_hash → 打包 zip → 上传 OBS
3. DB 同步：从 skill-description.json INSERT/UPDATE 技能元信息（含 category_id）

触发方式：
- asyncio 定时任务（每 30 分钟，启动即执行）
- 任何模式都启动（非 OBS 模式跳过上传步骤，DB 同步正常执行）

不处理删除——保持和原有 DB 同步逻辑一致（只加不删，以 skill-description.json 为权威）。
"""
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

# Issue #3229：SKILL.md 等文本文件首部的 UTF-8 BOM 会让前端 frontmatter 正则失配，
# 入库时统一剥离；_compute_skill_hash 对 BOM 不敏感，保证归一化后能命中 skip。
_UTF8_BOM = b"\xef\xbb\xbf"
_BOM_TEXT_EXTS = {".md", ".markdown", ".txt", ".yaml", ".yml", ".json"}


def _strip_utf8_bom(data: bytes) -> bytes:
    """剥离字节流首部连续的 UTF-8 BOM。"""
    while data.startswith(_UTF8_BOM):
        data = data[len(_UTF8_BOM):]
    return data


def _is_bom_text_file(name: str) -> bool:
    """判断文件是否属于做 BOM 规范化的文本类型（至少覆盖 SKILL.md）。"""
    base = os.path.basename(name).lower()
    return base == "skill.md" or os.path.splitext(base)[1] in _BOM_TEXT_EXTS


def _normalize_skill_dir_bom(skill_dir: str) -> int:
    """剥离技能目录内文本文件首部 BOM（原地改写），返回被改写的文件数。

    幂等：无 BOM 的文件不改写，第二轮调用返回 0。
    """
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


def _compute_skill_hash(skill_dir: str) -> str:
    """计算技能目录的内容 hash（遍历所有文件，按文件名排序，取完整 SHA-256）。

    文本文件参与 hash 前剥离首部 BOM（Issue #3229），使 BOM 有/无的同一技能
    得到相同 hash，避免每轮同步重复覆盖。
    返回 64 字符十六进制字符串。目录不存在返回空串。
    """
    if not os.path.isdir(skill_dir):
        return ""
    h = hashlib.sha256()
    for root, dirs, files in os.walk(skill_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", "__MACOSX", ".git"))
        for f in sorted(files):
            rel = os.path.relpath(os.path.join(root, f), skill_dir)
            h.update(rel.encode())
            try:
                with open(os.path.join(root, f), "rb") as fp:
                    data = fp.read()
                if _is_bom_text_file(f):
                    data = _strip_utf8_bom(data)
                h.update(data)
            except Exception:
                pass
    return h.hexdigest()  # 完整 64 字符十六进制


def _pack_skill_zip(skill_dir: str) -> bytes:
    """把技能目录打包成 zip 字节流。"""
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
    """按 skill-description.json 的分类 slug 解析 (cat_l1_id, cat_l2_id)。

    解析口径统一在 src.kernel.category（与 scene_sync 共用）；未命中返回 (0, 0)，
    调用方保留旧值（不写 0 覆盖）。Issue #2761。
    """
    from src.kernel.category import resolve_category_slugs  # noqa: PLC0415
    return resolve_category_slugs(info, dict_map, logger=logger, label="skill_sync")


def _record_unresolved(sink: dict, slug: str, skill_name: str) -> None:
    """按同步轮聚合未命中的 `sub_scene` slug（Issue #3798）。

    循环内的未命中只降 debug 进 sink，轮末由 `_log_unresolved_misses` 发 **≤1 条**
    聚合 WARNING，替代原来「每技能每轮一条」的刷屏（线上 576 条/小时）。
    结构：`slug → {"count": 次数, "skills": 样例技能名（≤3，去重）}`，
    与 #3796 在 `scene_sync` 落地的口径一致。
    """
    entry = sink.setdefault(slug, {"count": 0, "skills": []})
    entry["count"] += 1
    if skill_name and skill_name not in entry["skills"] \
            and len(entry["skills"]) < _UNRESOLVED_SAMPLE_LIMIT:
        entry["skills"].append(skill_name)


def _log_unresolved_misses(miss_sink: dict) -> None:
    """轮末输出 ≤1 条未命中聚合 WARNING（Issue #3798）；全部命中则一条都不发。

    文案刻意**不含**旧字面量 `has no matching skill_category slug`：Loki 侧按该串
    计数的告警规则必须归零（验收项），信号改由这条聚合行承载（slug + 命中次数 +
    ≤3 个样例技能），逐技能的明细降为 DEBUG。
    """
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
    """读取「启用中」的技能分类字典（`skill_category` 归 mgmt，走 owner 域 public）。

    Issue #3798：原实现把整段读取吞成 DEBUG——分库拓扑下字典不可用、或本表全部
    停用时 `cat_map` 为空、`category_id` 恒 0，日志里没有任何可判定信号（线上表现
    为 100% 未分类 + 无告警）。现在改为**每轮各 1 条** ERROR + 启动降级打点：

    - 读失败（异常：缺表 / DSN 不对 / 跨域通道坏）→ `reason=read_failed`；
    - 读到空字典（表在但无启用行，例如种子缺失或整表停用）→ `reason=empty`。

    两类都只降级、不中断同步（`category_id=0` 语义保持不变），因此每轮最多 1 条
    ERROR，不会回到「逐技能刷屏」。
    """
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
    """从 skill-description.json 数据同步官方技能元信息到 DB（INSERT/UPDATE，含 category_id）。

    唯一调用方：sync_official_skills()（worker 每 30 分钟调一次）。

    仅在实际数据变更时才 UPDATE + 更新 updated_at，避免 blanket UPDATE 架空 sort=latest。
    返回处理的 skill 数量。
    """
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
                if sub_scene and category_id == 0:
                    # Issue #3798：逐技能明细降 DEBUG 并进轮级 sink（轮末 1 条聚合 WARNING）
                    _record_unresolved(miss_sink, sub_scene, skill_name)
                    logger.debug(f"skill sync: skill '{skill_name}' sub_scene='{sub_scene}' "
                                 "unresolved in skill_category (aggregated per round)")
                new_l1, new_l2 = _resolve_skill_category(info, dict_map)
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
                    # 一级变更时才重置二级（一级未变且来源未给二级时保留旧二级，
                    # 避免「未命中不覆盖旧值」与跨父级脏数据两种问题）
                    from src.kernel.category import sync_category_target  # noqa: PLC0415
                    l1_id, l2_id = sync_category_target(new_l1, new_l2, old_l1, old_l2)
                    # Issue #2761：只补 auto 标签，保留既有 manual 标签
                    new_tags = (encode_tags(merge_tags(old_tags, tag_items))
                                if "tags" in info else (old_tags or ""))
                    # 只在数据实际变更时才 UPDATE（避免 blanket UPDATE 刷新 updated_at 架空 sort=latest）
                    fp_nonempty = old_fp and old_fp != ""
                    changed = (old_display != target_display or old_desc != description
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
                                (target_display, description, agent_type, sub_scene, category_id,
                                 l1_id, l2_id, new_tags, skill_name)
                            )
                        else:
                            c.execute(
                                "UPDATE skill SET display_name=?, description=?, agent_type=?, skill_path=?, sub_scene=?, category_id=?, cat_l1_id=?, cat_l2_id=?, tags=?, updated_at=datetime('now') WHERE skill_name=? AND scope='official'",
                                (target_display, description, agent_type, skill_path_val, sub_scene,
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


async def sync_official_skills_to_obs() -> dict:
    """OBS 同步：扫描本地 skill 目录，算 hash → 打包 → 上传 OBS（增量）。

    DB 同步由调用方（_skill_sync_worker）负责，此函数只做 hash + OBS 上传。
    返回 {"added": N, "updated": N, "skipped": N}。
    """
    from src.domains.runtime.storage import get_storage, skill_key, zip_cache_put, mem_cache_invalidate
    from src.domains.mgmt.public import get_skill_content_hash, update_skill_content_hash

    # 读 skill-description.json 获取官方技能清单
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

        # 解析本地目录路径
        skill_dir = os.path.join(SKILLS_DIR, skill_path)
        if not os.path.isdir(skill_dir):
            # 尝试 resolve_official_skill_path 的路径
            resolved = resolve_official_skill_path(skill_name)
            if resolved:
                skill_dir = os.path.dirname(resolved)
            if not os.path.isdir(skill_dir):
                logger.debug(f"skill dir not found: {skill_name}, skip")
                continue

        # 计算当前 content_hash（放线程池，不阻塞事件循环）
        loop = asyncio.get_running_loop()
        # Issue #3229：先做 BOM 归一化，确保 OBS zip 打包的是无 BOM 的字节流；
        # 归一化有实际改写时即使 hash 相同也重传一次，避免旧 zip 残留 BOM。
        bom_normalized = await loop.run_in_executor(None, _normalize_skill_dir_bom, skill_dir)
        current_hash = await loop.run_in_executor(None, _compute_skill_hash, skill_dir)
        if not current_hash:
            continue

        # 查 DB 的 content_hash 和 file_path（按 skill_name + scope 查主键 id + hash + file_path）
        skill_id, db_hash, db_file_path = get_skill_content_hash(skill_name)

        # skip 条件：hash 相同且（非OBS模式 或 file_path非空）；
        # 本轮刚剥离过 BOM 时 OBS 需重传一次以刷新存量 zip。
        if (db_hash == current_hash and (storage is None or db_file_path)
                and not (storage is not None and bom_normalized)):
            result["skipped"] += 1
            continue

        # hash 不同或技能不存在 → 需要同步
        object_key = ""
        if storage is not None:
            # OBS 模式：打包 zip → 上传 OBS（都放线程池，不阻塞事件循环）
            object_key = skill_key(scope="official", owner="", skill_name=skill_name)
            try:
                zip_data = await loop.run_in_executor(None, _pack_skill_zip, skill_dir)
                await loop.run_in_executor(None, storage.save_bytes, object_key, zip_data)
                # 失效两级缓存：磁盘 zip 缓存用新数据覆盖（带 content_hash 供跨节点校验），内存 SKILL.md 缓存直接清除
                zip_cache_put(object_key, zip_data, current_hash, skill_id)
                mem_cache_invalidate(object_key)  # Issue #444：object_key 口径（原 skill_name 与新 key 口径不一致）
                logger.info(f"uploaded skill to OBS: {skill_name} -> {object_key}")
            except Exception as e:
                logger.error(f"upload skill {skill_name} to OBS failed: {e}")
                continue

        # 按主键 id 更新 DB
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
    """P46.4 skill 侧 stale 检测（只读，铁律 1.0：零 DB 写）。

    DB 中 scope='official' 但 skill-description.json 已不存在的行 → warning + 计数；
    停用由管理员手工执行。json 解析失败/写入中断时跳过本轮（不出具误报名单）。
    """
    if not traversal_complete:
        logger.warning("skill sync: DB sync incomplete, skipping stale detection this cycle")
        return 0
    try:
        # 同 _sync_skills_to_db：skill 归 runtime 域，按 owner 域解析连接。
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
    """官方技能行幂等补齐（供启动期 seed；表归 runtime 域）。

    不覆盖已有行：只 INSERT OR IGNORE；后续 sync_official_skills 会按
    skill-description.json 更新元信息。
    """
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
    except Exception as exc:  # 缺表/分库未就绪：调用方降级
        logger.warning(f"seed official skill skipped skill={skill_name}: {exc}")
        return False


#: 官方精选技能清单（单一真源，runtime 域自持）：db_setup._init_skill_featured
#: （legacy 迁移段）与本模块的时序兜底重放共用同一份，防两处清单漂移。
FEATURED_OFFICIAL_SKILLS = ["vod", "issue-advance", "implementation", "pr"]

_seed_meta_reapplied = False


def reapply_official_seed_meta() -> None:
    """全新库首启时序兜底（数据自愈，成功后每进程至多一次）。

    背景（本地新库 2026-11-30 实测）：legacy 全量迁移段跑在官方技能入库之前——
    `_init_skill_featured` 与 runtime 迁移 202611230002 分类挂靠在空 skill 表上
    空转，而 legacy-stamp 盖帽把 backfill 结果一并盖章（_LEGACY_BLOCKED_DDL 只
    覆盖破坏性 DDL，backfill raise 不阻止打帽），迁移层从此永不重试。结果是
    新部署的技能市场「全部技能无分类 + 精选为空」，与存量库（现网）表现分叉。

    本函数在官方技能 DB 同步完成后就地重放这两条幂等种子：
    - is_featured=1（FEATURED_OFFICIAL_SKILLS，仅对当前为 0 的行 UPDATE）；
    - 分类挂靠 cutover_official_skills(conn=runtime 库连接)（幂等；官方名单与
      映射表漂移时 raise，只记 WARNING 不阻断同步，下轮同步重试）。

    架构守护 A11（PR #2654 审查）：skill 归 runtime 域，而 skill sync 可能被
    mgmt 进程（grape_server）调度——必须走 owner 域连接 `db_pair("runtime")`，
    不能用进程库 session_manager.db（三库拓扑下没有 skill 表，SELECT 直接
    「表不存在」且被吞）。同时重放失败不置成功位，下轮同步重试。
    """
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
    """官方技能版本号对账（详情页版本历史 vs SKILL.md frontmatter version）。

    用户口径：官方技能 SKILL.md 携带版本号，定期同步时若与「技能详情页版本历史
    最新记录」不一致，则以 SKILL.md 为准补一条版本历史（内容已随目录/OBS 同步
    更新，历史补齐后详情页版本与「版本历史」Tab 即一致）。

    规则（append 新行 / refresh 最新行，均不覆盖历史旧行）：
    - 版本历史为空 → 直接补录 SKILL.md 版本（缺失字段按既有口径回落 1.0.0）；
    - 历史最新 == SKILL.md 版本 且本轮目录内容有变化（synced_names 命中）→
      **原地刷新最新行** uploaded_at/uploaded_by，标记「该版本内容已更新」；
      内容无变化 → 不动（否则每 30 分钟空转刷时间戳，历史失真）；
    - 历史最新 != SKILL.md 版本 且该版本号未出现过 → 追加一行（change_note 注明
      来源为官方同步；UNIQUE(skill_id, version) 兜底防重）；
    - 该版本号已在历史中出现过（如历史回退场景）→ 不重复补录、不改旧行。

    skill 归 runtime 域：写库走 owner 域连接（与 _sync_skills_to_db 同口径）。
    返回写操作条数（append + refresh）；任何异常只 WARNING 不阻断同步主流程。
    """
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
                        # 版本号未变：仅当本轮内容实际更新时原地刷新最新行的时间戳
                        # （不追加同版本行——UNIQUE 约束；不动任何历史旧行）。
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
    """完整同步：远程下载 → DB 同步（含 stale 检测）→ OBS 同步 → 串行场景同步。

    每步独立 try/except，失败不阻塞后续步骤。
    Issue #179: 补齐 skill 远程同步能力，参考 scene_sync 的 _download_repo_zip 模式。
    R31: 步骤 4 串行调用 sync_official_scenes（复用 repo_root + skill 表已就绪）。
    §3.5: whole-body try/finally 保证任何退出路径都清理临时目录（含父目录）。
    铁律 1.0: 全程无删除/停用语义，stale 只读检测+报告。
    """
    import time as _time
    import httpx
    from src.domains.runtime.storage.scene_sync import _download_repo_zip_with_retry, _get_sync_token

    result = {"json_merged": 0, "dirs_synced": 0, "dirs_skipped": 0, "db_synced": 0,
              "obs_added": 0, "obs_updated": 0, "obs_skipped": 0, "stale_skill": 0,
              "version_refreshed": 0}
    _cycle_start = _time.monotonic()

    repo_root = None  # path to the extracted ZIP root directory
    synced_names: set = set()  # 本轮目录内容实际变化的官方技能（版本历史刷新的判据）

    # §3.5 whole-body try/finally：唯一清理点，覆盖所有退出路径
    # （包括步骤 1-3 的 except handler 自身抛异常的情况——P45 同类 bug 的预防）。
    try:
        # 1. 远程同步：下载 zip（§8.7 网络重试）→ 合并 json → 拷贝 skill 目录
        try:
            token = _get_sync_token()
            # R25.6: 公开仓库匿名即可下载，token 非硬前提。空 token 仍发起下载。
            async with httpx.AsyncClient(timeout=60.0) as client:
                try:
                    repo_root = await _download_repo_zip_with_retry(client, token)
                except Exception as e:
                    logger.warning(f"skill sync: download repo zip failed: {e}")
                    repo_root = None

            if repo_root:
                # 读远程 skill-description.json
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

                # 同步 skill 文件目录（增量 hash 比对，分布式锁保护）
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
                                local_hash = _compute_skill_hash(local_skill_dir)
                                if remote_hash == local_hash:
                                    # Issue #3229：hash 相同也不放过存量 BOM，就地归一化本地目录
                                    if _normalize_skill_dir_bom(local_skill_dir):
                                        logger.info(f"skill sync: normalized BOM in local dir {skill_name}")
                                    result["dirs_skipped"] += 1
                                    continue
                                if os.path.isdir(local_skill_dir):
                                    shutil.rmtree(local_skill_dir, ignore_errors=True)
                                os.makedirs(os.path.dirname(local_skill_dir), exist_ok=True)
                                shutil.copytree(remote_skill_dir, local_skill_dir, dirs_exist_ok=True)
                                # Issue #3229：拷入后统一剥 BOM，保证本地目录与后续 OBS zip 无 BOM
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
                obs_result = await sync_official_skills_to_obs()
                result["obs_added"] = obs_result.get("added", 0)
                result["obs_updated"] = obs_result.get("updated", 0)
                result["obs_skipped"] = obs_result.get("skipped", 0)
            except Exception as e:
                logger.exception(f"skill sync: OBS sync failed: {e}")

        # 4. R31 串行场景同步：skill 表已就绪，复用已下载的 repo_root。
        #    §6.3 外层锁续期（to_thread 卸载）：锁被抢 → 中止本轮剩余步骤。
        #    §8.8 滚动升级避让：非阻塞试探旧 scene_sync 锁，抢不到=旧实例在跑 → 跳过本轮场景步骤。
        try:
            from src.kernel.lock import acquire_lock as _al, release_lock as _rl
            from src.domains.runtime.storage.scene_sync import sync_official_scenes
            # §6.3 外层锁续期（to_thread 卸载，与下方 acquire/release 一致）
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
    """R31 合并后的唯一定时同步 worker：启动即执行，之后每 interval 秒。

    调用 sync_official_skills() 完成完整同步：
    远程下载 → DB 同步（含 stale 检测）→ OBS 同步 → 串行场景同步。

    P1-D (Issue #357): Distributed lock ensures only one worker executes
    sync when uvicorn runs with --workers N.
    §8.7/UC12-4: 连续 3 轮失败升级 ERROR（监控关键字告警持续故障，单轮失败保持原级别）。
    """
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
    """续期外层 `skill_sync` 锁；续不上时按同一 holder 重抢一次。

    为什么需要重抢：同一进程里可能存在不止一个调度器（历史上 main / server_tasks /
    grape_server 三个入口各调一次 start_skill_sync_scheduler，而它并不幂等）。
    两个 worker 共用模块级的锁 holder，A 的 release 会按 holder 删掉 B 刚拿到的行，
    B 在下一轮续期时就必然失败并放弃剩余步骤——日志表现为每轮一条
    `outer lock lost before <stage>`，而场上其实只有一个存活进程。

    重抢成功说明「行被自己人删了」（竞态，WARN，继续本轮）；续期与重抢都失败说明
    锁真被别的实例接管（INFO，跳过本轮）；过程中抛异常说明锁服务异常（ERROR，跳过）。

    `stage` 仅用于日志定位（DB sync / OBS / scene step），不影响续期语义。
    """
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
    """Issue #3742：阶段开始前续期外层 `skill_sync` 锁，续不上即中止本轮剩余步骤。

    锁被其它实例接管后仍继续上传 OBS / 写 DB 就是多实例并发写同一份产物，与
    「单实例独占同步」目标冲突。因此续期失败（被接管 INFO / 锁服务异常 ERROR）一律
    返回 False，由调用方跳过本轮 OBS、场景等剩余步骤（锁已不归本实例，无权续跑）。
    """
    if await _ensure_outer_lock(stage=stage):
        return True
    logger.info(f"skill sync: aborting remaining steps this cycle, outer lock lost before {stage}")
    return False


_scheduler_task: "asyncio.Task | None" = None


def start_skill_sync_scheduler():
    """启动定时同步调度（任何模式都启动，**且幂等**）。

    三个入口都会调用本函数（`src/api/main.py`、`src/api/server_tasks.py`、
    `src/api/grape_server.py`）。此前每次调用都新建一个 worker，同一进程里便跑着
    2 个定时任务：它们共用模块级 holder，互相删对方的锁行，触发
    `outer lock lost before scene step` 并让场景同步步骤被跳过。
    现在只保留一个实例；已存在且未结束则直接返回。
    """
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
    """优雅关闭：cancel 所有定时任务并等待退出。"""
    global _scheduler_task
    for t in _bg_tasks:
        t.cancel()
    await asyncio.gather(*_bg_tasks, return_exceptions=True)
    _scheduler_task = None
    log.info("skill sync scheduler stopped")
