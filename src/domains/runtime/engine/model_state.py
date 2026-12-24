"""引擎模型段状态（Issue #6456）。

放在独立模块而不是路由里：路由模块导入会拉起整个 app（DB/配置单例），
单测要能只验这段判定逻辑。
"""

from src.kernel.task_states import ACTIVE_TASK_STATUSES, TERMINAL_TASK_STATUSES

# 活动态以 kernel 词表为准：新增活动态自动进 pending 口径，等待自报期不会被误报成「未采集」
MODEL_PENDING_TASK_STATES = frozenset(ACTIVE_TASK_STATUSES)
# 终态侧同源派生（completed 除外）：kernel 新增终态时自动进 interrupted 口径，
# 不会把「任务没跑完」误报成 missing（缺陷）
MODEL_INTERRUPTED_TASK_STATES = frozenset(TERMINAL_TASK_STATUSES) - {"completed"}


def _canonical_engine_key(name: str) -> str:
    """实例名 → 规范引擎键（精确命中优先，其次最长前缀；未命中返回空串）。

    云模板 runtime 名是四段实例名（`dsh:template:openai:42`）或带设备后缀的
    实例名（`aishell-worker-abc`），registry 精确匹配查不到。这里用 registry
    全集（canonical+aliases）做前缀匹配，刻意不取 prefix_map：后者按设计排除
    is_default（opencode）与 ghost（cursor）引擎，供 instances.canonical_engine
    的未知名兜底口径使用；状态机若沿用它，默认引擎的状态会恒为 unknown。
    未命中返回空串而不是兜底——查不到的实例名应保持 unknown，不能误当已知引擎。
    """
    from src.domains.runtime.engine.descriptor import get_registry
    n = (name or "").strip().lower()
    if not n:
        return ""
    reg = get_registry()
    exact = reg.get(n)
    if exact is not None:
        return exact["canonical"]
    best_key = ""
    best_val = ""
    for canonical, desc in reg.all().items():
        for candidate in [canonical, *desc.get("aliases", [])]:
            if n.startswith(candidate) and len(candidate) > len(best_key):
                best_key, best_val = candidate, canonical
    return best_val if best_key else ""


def engine_model_state(task_status: str, task_id: str, models: list,
                       engine_name: str, usage_present: bool = False) -> str:
    """引擎模型段的状态，用来区分「还没采集」和「真的没有」。

    - `collected`：本次任务已有用量行（有模型名）
    - `no_model`：台账已落用量行但行全部缺模型名（哨兵行）——采集没缺陷，
      缺的是名字；与 `missing`（一行都没落）分开，不能把「已采集缺名」
      误报成「未采集」
    - `pending`：任务还没收尾（用量行是任务结束才写的）
    - `unsupported`：该引擎 descriptor 声明 usage.mode=none，本来就不采集
    - `interrupted`：任务没正常跑完（失败/超时回收/取消）且没落行——失联常态，不是缺陷
    - `missing`：任务正常完成、引擎应采集却没落行（缺陷，可查）
    - `unknown`：还没派发 / 无引擎信息
    """
    if models:
        return "collected"
    if usage_present:
        return "no_model"
    if not task_id or not task_status:
        return "unknown"
    if task_status in MODEL_PENDING_TASK_STATES:
        return "pending"
    if not engine_name:
        return "unknown"
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        # 实例名（云四段名 aishell-worker-xxx 等）先归一成规范引擎键再查；
        # 归一未命中不是「声明不采集」，是查不到——保持 unknown
        _key = _canonical_engine_key(engine_name)
        if not _key or reg.get(_key) is None:
            return "unknown"
        mode = reg.usage_mode(_key)
    except Exception as _e:
        import logging as _logging
        _logging.getLogger("engine.model_state").debug(
            "usage_mode lookup failed for %s: %s", engine_name, _e)
        return "unknown"
    if mode in ("", "none"):
        return "unsupported"
    # 终态但没有用量行：分「任务没跑完」和「跑完了却没落库」两种，前者是 worker 失联/失败的正常后果
    return "interrupted" if task_status in MODEL_INTERRUPTED_TASK_STATES else "missing"
