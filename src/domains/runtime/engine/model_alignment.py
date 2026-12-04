"""引擎模型对齐状态落库（Issue #4526 B 档）。

背景：安装期「模型名 vs 网关 /v1/models」校验此前被接成整机硬门——一处
`custom_providers[*].model` 过期就让 worker 永久停在旧版（实测停版 3 天、69 次
重试）。修复后的口径：

- 安装期（`scripts/install-worker.sh` / `.ps1`）只 WARN，不阻断代码升级；
- worker 注册期对 hermes / opencode 各自校验（`registry.validate_registration_model`），
  结果随注册 payload 的 `model_alignment` 上报；
- 服务端落 `agent_runtimes.model_alignment / model_alignment_reason /
  model_checked_at` 三列（本模块），平台侧可查询；
- `misaligned` 只把**该引擎**置 `healthy=0`（service 端 engine_select 不派单），
  同机其它引擎与整机代码升级不受影响。

取值固定为 `ok|misaligned|unreachable|skipped`（另有 `no_config` /
`no_validatable_target` 归一为 `skipped`，与 engine_model 的三分口径一致）。
"""
from __future__ import annotations

from datetime import datetime, timezone

from src.kernel.config import log

#: 落库枚举（验收按该字段断言；新增取值必须先改这里与 docs/deployment/model-gateway-alignment.md）
ALIGNMENT_STATUSES = ("ok", "misaligned", "unreachable", "skipped")

#: engine_model 的细分状态 → 落库枚举（no_config / no_validatable_target 视为「跳过」）
_STATUS_MAP = {
    "ok": "ok",
    "misaligned": "misaligned",
    "unreachable": "unreachable",
    "disabled": "skipped",
    "no_config": "skipped",
    "no_validatable_target": "skipped",
    "not_applicable": "skipped",
}

#: C 档告警阈值（同因连续失败次数）。取值来源：Issue #4526「期望改动 C」
#: 「同一 worker 因同一原因连续失败 N 次（建议 3）后放行安装并保留显式告警」，
#: 验收标准 6 以「连续第 3 次」为断言口径；安装侧
#: `scripts/install-worker.sh` 的 `MODEL_GATE_ALERT_THRESHOLD` 与之同值，
#: 改一处必须同步另一处（见 docs/deployment/model-gateway-alignment.md §4）。
CONSECUTIVE_FAILURE_ALERT_THRESHOLD = 3

_COLUMNS = ("model_alignment", "model_alignment_reason", "model_checked_at")


def normalize_status(status: str | None) -> str:
    """细分状态 → 落库枚举；未知状态按 skipped（不因校验器新值写脏列）。"""
    return _STATUS_MAP.get(str(status or "").strip().lower(), "skipped")


def normalize(reported) -> dict:
    """归一 worker 上报：空缺/非 dict → 不落库（返回空 status）。"""
    if not isinstance(reported, dict) or not reported.get("status"):
        return {"status": "", "reason": "", "checked_at": "", "consecutive_failures": 0}
    try:
        streak = int(reported.get("consecutive_failures") or 0)
    except Exception:
        streak = 0
    return {
        "status": normalize_status(reported.get("status")),
        "reason": str(reported.get("reason") or "")[:255],
        "checked_at": str(reported.get("checked_at") or
                          datetime.now(timezone.utc).isoformat())[:64],
        "consecutive_failures": max(0, streak),
    }


def apply_registration_state(c, runtime_id: int, engine_name: str,
                             reported=None) -> dict:
    """注册落库（幂等）：写三列；`misaligned` → 该引擎 `healthy=0`。

    只消费 worker 上报——远端 worker 的引擎配置不在服务端主机上，服务端自行
    读本地 config 会误判。未上报（旧 worker / 非模型引擎）→ 不动列，保持旧行为。
    永不放行「healthy 回写 1」：ACP/CLI 健康由注册 payload 与 #700 守卫决定，
    这里只做「只拦受影响引擎」的单向降级。
    """
    state = normalize(reported)
    if not state["status"]:
        return {"engine": (engine_name or "").strip(), "status": "",
                "reason": "worker did not report model alignment", "applied": False}
    reason = state["reason"]
    if (state["status"] == "misaligned"
            and state["consecutive_failures"] >= CONSECUTIVE_FAILURE_ALERT_THRESHOLD):
        # C 档兜底：连续同因失败次数随注册上报，平台记录里保留升级期告警线索。
        # 缩小 reason 先把标记的位子留出来：否则 255 字原因会把标记整体截掉
        # （复审 Required）。标记只对失败态有意义，`ok`/`unreachable` 不追加。
        marker = "consecutive_failures=%d" % state["consecutive_failures"]
        keep = max(0, 255 - len(marker) - 1)   # -1 为分隔符 ';'
        reason = (reason[:keep] + ";" if reason else "") + marker
        reason = reason[:255]
    try:
        c.execute(
            "UPDATE agent_runtimes SET model_alignment=?, model_alignment_reason=?, "
            "model_checked_at=?, healthy=CASE WHEN ?='misaligned' THEN 0 ELSE healthy END "
            "WHERE id=?",
            (state["status"], reason, state["checked_at"], state["status"], runtime_id))
    except Exception as e:  # noqa: BLE001 - 落库失败不阻断注册主链路
        log.warning(f"model_alignment: apply registration state failed "
                    f"(runtime={runtime_id}, engine={engine_name}): {e}")
        return {**state, "engine": (engine_name or "").strip(), "applied": False}
    if state["status"] == "misaligned":
        log.error(f"model_alignment: engine={engine_name} runtime={runtime_id} "
                  f"misaligned → healthy=0 (only this engine is blocked): {reason[:200]}")
    else:
        log.info(f"model_alignment: engine={engine_name} runtime={runtime_id} "
                 f"status={state['status']}")
    return {**state, "reason": reason, "engine": (engine_name or "").strip(),
            "applied": True}


def verify_alignment_columns(conn) -> None:
    """迁移后置校验：三列在位才盖章（缺列则抛错，下次启动重试）。

    探列走 `ddl_safety.table_columns` 单一入口（双后端）——裸发 `PRAGMA table_info`
    在 MySQL 后端不成立，会把「探不到列」误判成「缺列」或直接抛语法错（复审 Required）。
    表不在本库 / 是跨库视图时由迁移侧 `_assert_owner_base_table` 先拦，这里只判列，
    并按「探不到 = 缺列」处理（探列失败绝不当作通过）。
    """
    from src.kernel.ddl_safety import table_columns

    present = set(table_columns(conn.cursor(), "agent_runtimes"))
    missing = [c for c in _COLUMNS if c not in present]
    if missing:
        raise RuntimeError(
            f"202611270006 post_check 未收敛：agent_runtimes 缺列 {missing}")
    log.info("202611270006 post_check 通过：agent_runtimes 模型对齐三列在位")
