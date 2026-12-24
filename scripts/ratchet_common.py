from __future__ import annotations

OK = "ok"
DRIFT_UP = "drift_up"
DRIFT_DOWN = "drift_down"


class BaselineIncreaseRefused(RuntimeError):
    pass


def evaluate_drift(name: str, baseline_total: int, measured_total: int) -> str:
    if measured_total > baseline_total:
        return DRIFT_UP
    if measured_total < baseline_total:
        return DRIFT_DOWN
    return OK


def emit_drift(name: str, baseline_total: int, measured_total: int, update_hint: str) -> str:
    return (f"✗ RATCHET-DRIFT {name}: 基线 {baseline_total} ≠ 实测 {measured_total}，"
            f"需刷新基线（{update_hint}）；实测值={measured_total}")


def guard_update(name: str, baseline_total: int, measured_total: int,
                 allow_increase: bool) -> None:
    if allow_increase or measured_total <= baseline_total:
        return
    raise BaselineIncreaseRefused(
        f"✗ RATCHET-INCREASE-REFUSED {name}: 实测 {measured_total} > 基线 {baseline_total}，"
        f"棘轮只允许收紧；确需抬升请显式加 --allow-increase；实测值={measured_total}")


def guard_update_items(name: str, added: set[str], allow_increase: bool) -> None:
    if allow_increase or not added:
        return
    listed = sorted(added)
    sample = "、".join(listed[:5]) + (" …" if len(listed) > 5 else "")
    raise BaselineIncreaseRefused(
        f"✗ RATCHET-INCREASE-REFUSED {name}: 基线外新增 {len(listed)} 条（{sample}），"
        f"名单只允许收紧；确需扩名单请显式加 --allow-increase")
