import re


def sanitize_device(device_name: str, max_len: int = 24) -> str:
    s = (device_name or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    if len(s) <= max_len:
        return s
    m = re.search(r"(\d+)$", s)
    tail = m.group(1) if m else s[-3:]
    head = s[: max(1, max_len - len(tail) - 1)]
    return f"{head}-{tail}".strip("-")[:max_len].strip("-")


# 引擎显示名映射（内部标识 → 用户可见名）。
# hwcloud → aishell（2026-10-13）：DB name/路由键/binary 全部保持 hwcloud 不动，
# 仅展示层（instance_name 派生前缀/display_name/前端卡片）用 AIShell。
# 显示名要求 sanitize_device 合法（小写字母数字）；注册时 display_name 用大写 AIShell。
ENGINE_DISPLAY_NAMES = {
    "hwcloud": "aishell",
}

# 引擎名规范化表（aishell-dsh 接入，2026-11-06）：实例名前缀 → 规范引擎键。
# 解决散落各处的 startswith/in 判定顺序问题（aishell-dsh 必须先于 aishell 命中）：
# 匹配用最长前缀（与书写顺序无关），所有引擎判定点统一改走 canonical_engine()。
# 注意：hwcloud 与 aishell 前缀都映射回 hwcloud 后端（D1：旧名不动，backend 键不变）。
# [P0b B3] 表数据源=engine/descriptors/*.json（prefix_map 派生：canonical+aliases，
# 排除 is_default 与 ghost 引擎）；drift 守卫对账（本处已派生则恒一致）。
def _descriptor_prefix_map() -> dict[str, str]:
    from src.domains.runtime.engine.descriptor import get_registry
    return get_registry().prefix_map()

ENGINE_CANONICAL_PREFIXES = _descriptor_prefix_map()


def canonical_engine(engine_name: str | None) -> str:
    name = (engine_name or "").strip().lower()
    best_key = ""
    best_val = ""
    for prefix, canonical in ENGINE_CANONICAL_PREFIXES.items():
        if name.startswith(prefix) and len(prefix) > len(best_key):
            best_key, best_val = prefix, canonical
    return best_val if best_key else "opencode"


def canonical_engine_exact(engine_name: str | None) -> str:
    """Canonical/alias normalization from the descriptor meta only.

    The first colon segment is the engine slot of composite names (sandbox
    ``engine:template:provider:id`` / legacy ``engine:session:credential``); the
    whole string is matched exactly otherwise. No prefix inference — a name that
    is neither a canonical id nor a declared alias yields ``""`` so callers can
    fail closed and keep the original value.
    """
    from src.domains.runtime.engine.descriptor import get_registry
    n = (engine_name or "").strip().lower()
    if not n:
        return ""
    return get_registry().resolve(n.split(":", 1)[0])


def normalize_engine_name(engine_name: str | None) -> str:
    """Write-side normalization: canonicalize the engine slot, keep composite tail.

    ``AISHELL`` -> ``hwcloud``; ``aishell:tpl:prov:1`` -> ``hwcloud:tpl:prov:1``.
    Unresolvable values are returned unchanged (fail-closed, no guessing).
    """
    raw = (engine_name or "").strip()
    if not raw:
        return raw
    canonical = canonical_engine_exact(raw)
    if not canonical:
        return raw
    _, sep, tail = raw.partition(":")
    return f"{canonical}{sep}{tail}" if sep else canonical


def engine_uid_seed_name(engine_name: str | None) -> str:
    """Name seed for ``engine_uid`` derivation: the canonical engine form.

    Engines without cloud anchors derive ``engine_uid`` over the name, so every
    derivation path — registration, local refresh, anchor rebase, and the
    backfill/rederive migrations — must feed the same string. Registration
    persists the canonical name, hence canonical is the seed: feeding the raw
    reported alias instead makes one row derive two uids and rebase its
    reference track on the next rederive.
    """
    return normalize_engine_name(engine_name)


def canonical_engine_of_runtime(name: str | None, runtime_info=None) -> str:
    """Canonical engine of a stored runtime row.

    Registration writes ``runtime_info.engine_type`` as the authoritative engine
    anchor; validate it against the descriptor meta before trusting it, then fall
    back to the row ``name``. Empty means "cannot attribute" (fail-closed).
    """
    import json
    ri = runtime_info
    if isinstance(ri, str):
        try:
            ri = json.loads(ri) if ri.strip() else {}
        except (ValueError, TypeError):
            ri = {}
    hint = ri.get("engine_type") if isinstance(ri, dict) else ""
    from src.domains.runtime.engine.descriptor import get_registry
    reg = get_registry()
    resolved = reg.resolve(str(hint or ""))
    if resolved:
        return resolved
    return canonical_engine_exact(name)


def page_type_of_instance(engine_name: str | None) -> str:
    n = (engine_name or "").strip().lower()
    if not n:
        return ""
    from src.domains.runtime.engine.descriptor import get_registry
    _pt = get_registry().page_type
    c = canonical_engine(n)
    if c == "aishell-dsh":
        return "aishell-dsh"
    if c == "hwcloud":
        return "aishell"
    # [云四段名] engine:template:platform:provider——canonical 已按首段解析出权威类型。
    # 不得落入下方旧轨 includes 兜底：模板名段可含任意引擎词（hermes-git-a-ode），
    # 旧序 hermes 先于 opencode → opencode:hermes-* 被误判为 hermes，引擎页
    # hermes 筛选出现 opencode 云引擎（aw11 E-02 实测 2026-11-16；前端
    # DashboardView.engEngineTypeOf 2026-11-12 已同族修复，此处对齐）。
    if ":" in n:
        return c
    if c != "opencode":
        return _pt(c)
    # 旧轨兜底：名字中段包含引擎词的历史形态（顺序冻结：aishell-dsh 先于
    # aishell/hwcloud，codearts/codex 先于 atomcode）
    if "aishell-dsh" in n:
        return _pt("aishell-dsh")
    if "aishell" in n or "hwcloud" in n:
        return _pt("hwcloud")
    if "hermes" in n:
        return _pt("hermes")
    if "opencode" in n:
        return _pt("opencode")
    if "codearts" in n:
        return _pt("codearts")
    if "codex" in n:
        return _pt("codex")
    if "atomcode" in n:
        return _pt("atomcode")
    return ""


# usage 为空时值得短重试的引擎（日志/账本异步落盘型）；aishell-dsh 的账本
# 在会话文件（二期解析），一期虽无 usage 也保留重试口径一致。
# [P0b B3] 清单数据源=descriptor usage_retry 位。
def _descriptor_usage_retry() -> set[str]:
    from src.domains.runtime.engine.descriptor import get_registry
    return {c for c, d in get_registry().all().items() if d.get("usage_retry")}

USAGE_RETRY_ENGINES = _descriptor_usage_retry()


def usage_retry_engine(engine_name: str | None) -> bool:
    return canonical_engine(engine_name) in USAGE_RETRY_ENGINES


def engine_display_name(engine_type: str) -> str:
    et = (engine_type or "engine").strip().lower()
    return ENGINE_DISPLAY_NAMES.get(et, et)


def to_display(name: str) -> str:
    et = (name or "").strip().lower()
    dn = ENGINE_DISPLAY_NAMES.get(et, "")
    if not dn:
        return name or ""
    return dn.upper() if dn == "aishell" else dn


def local_engine_device_name(host_name: str | None, local_hostname: str | None = None) -> str:
    if not local_hostname:
        # Issue #2094：设备身份统一走 engine_host()（GRAPE_HOSTNAME 优先，容器
        # 重建不漂移）；本函数本身就是「本机直连引擎挂载设备名」的单一来源，
        # 设备视图与凭据任务聚合共用，不得绕开 host_identity 直取系统主机名。
        try:
            from src.kernel.host_identity import engine_host
            local_hostname = engine_host()
        except Exception:
            local_hostname = ""
    return (host_name or local_hostname or "").strip()


def engine_mounts_to_credential(credential_id, host_name: str | None,
                                cred_device_name: str | None) -> bool:
    if (credential_id or 0) != 0:
        return False
    dev = (cred_device_name or "").strip()
    if not dev:
        return False
    return local_engine_device_name(host_name) == dev


def instance_name(engine_type: str, device_name: str, credential_id) -> str:
    et = engine_display_name(engine_type)
    suffix = sanitize_device(device_name)
    if not suffix:
        suffix = f"cred{credential_id or 0}"
    return f"{et}-{suffix}"


def resolve_instance_id(engine_name: str, scope: str | None = None) -> int | None:
    if not engine_name:
        return None
    target = engine_name.strip().lower()
    from src.domains.runtime import public as _rt_inst

    if scope:
        _rows = _rt_inst.read_all_any("runtimes_for_instance_scan_scope", (scope,))
    else:
        _rows = _rt_inst.read_all_any("runtimes_for_instance_scan")
    for rid, et, cid, dev, cst in _rows:
        # 双名匹配（ENGINE_DISPLAY_NAMES 引入后的兼容）：先试新派生名
        # （aishell-worker-xxx），再试原名派生（hwcloud-worker-xxx）——历史
        # 保存的 Agent 绑定/Chat 配置仍是旧名，改名不断链。
        _new = instance_name(et, dev or "", cid)
        _old = f"{(et or 'engine').strip().lower()}-{sanitize_device(dev or '') or f'cred{cid or 0}'}"
        if _new == target or (_new != _old and _old == target):
            # 可用：本机直连（cred 0）、凭据行不存在（LEFT JOIN 无行，测试/新环境）、凭据 active；
            # 仅凭据存在且 revoked 的旧行排除（2026-08-17 修复）
            if (cid or 0) == 0 or cst is None or cst == "active":
                return rid
    return None


def runtime_instance_name(runtime_id) -> str:
    if not runtime_id:
        return ""
    try:
        from src.domains.runtime import public as _rt_name

        row = _rt_name.read_one_any("runtime_instance_row", (runtime_id,))
        if row:
            return instance_name(row[0], row[1] or "", row[2] or 0)
    except Exception:
        pass
    return ""


def scope_of_runtime(rid: int) -> str | None:
    if not rid:
        return None
    from src.domains.runtime import public as _rt_scope

    row = _rt_scope.read_one_any("runtime_credential_id", (rid,))
    if not row:
        return None
    cid = row[0] or 0
    if not cid:
        return "global"
    r2 = _rt_scope.read_one_any("runtime_credential_scope", (cid,))
    return r2[0] if r2 else "global"


def engine_type_of_runtime(rid: int) -> str:
    if not rid:
        return ""
    try:
        from src.domains.runtime import public as _rt_type

        row = _rt_type.read_one_any("agent_runtime_name_by_id", (rid,))
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _lock():
    from src.kernel.session_manager import db_lock
    return db_lock


def _db():
    from src.kernel.session_manager import db
    return db
