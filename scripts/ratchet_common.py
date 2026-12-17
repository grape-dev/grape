#!/usr/bin/env python3
"""棘轮计数的公共口径：漂移自检与「只许收紧」的基线更新守卫。

async_blocking / undefined_names / f811 与 tests/runtime 的 quarantine 清单都遵循同一条
规则：基线是**当前实际计数**的快照，实测与基线不等就是基线与代码脱节，必须显式刷新，
而不是笼统报「门禁红」。基线陈旧时，门禁报出的「新增」里混着存量违规，把基线漂移算在
本任务头上，报警因此失去区分力。

刷新同样需要守卫：`--update-baseline` 默认只在实测下降时允许（收紧），实测上升
必须额外带 `--allow-increase` 显式确认，避免「跑一次 --update 就把新增违规记进
基线」——抬升基线等于豁免，事后无人能分辨哪一处是新增。

计数式棘轮按总数判定；名单式基线（quarantine）按新增条目判定，见 `guard_update_items`。

退出码由调用方决定，本模块只给判定与文案。
"""
from __future__ import annotations

OK = "ok"
DRIFT_UP = "drift_up"
DRIFT_DOWN = "drift_down"


class BaselineIncreaseRefused(RuntimeError):
    """实测高于基线却未带 --allow-increase：拒绝抬升（棘轮只允许收紧）。"""


def evaluate_drift(name: str, baseline_total: int, measured_total: int) -> str:
    """返回 ok / drift_up / drift_down。

    `name` 只用于调用点的可读性：判定本身与棘轮名无关，所有棘轮同一口径。
    """
    if measured_total > baseline_total:
        return DRIFT_UP
    if measured_total < baseline_total:
        return DRIFT_DOWN
    return OK


def emit_drift(name: str, baseline_total: int, measured_total: int, update_hint: str) -> str:
    """漂移的单行报错文案：基线、实测、刷新指引三者都要在，否则无从复算。"""
    return (f"✗ RATCHET-DRIFT {name}: 基线 {baseline_total} ≠ 实测 {measured_total}，"
            f"需刷新基线（{update_hint}）；实测值={measured_total}")


def guard_update(name: str, baseline_total: int, measured_total: int,
                 allow_increase: bool) -> None:
    """基线更新前的守卫：上升必须显式 `--allow-increase`，否则抛 BaselineIncreaseRefused。"""
    if allow_increase or measured_total <= baseline_total:
        return
    raise BaselineIncreaseRefused(
        f"✗ RATCHET-INCREASE-REFUSED {name}: 实测 {measured_total} > 基线 {baseline_total}，"
        f"棘轮只允许收紧；确需抬升请显式加 --allow-increase；实测值={measured_total}")


def guard_update_items(name: str, added: set[str], allow_increase: bool) -> None:
    """名单式基线（quarantine）的更新守卫：新增条目非空就必须显式 `--allow-increase`。

    名单不能按条目总数判：一处修复与一处新增会互相抵消，总数不变却已把全新失败记进
    基线。只有「新增集合为空」才是收紧。
    """
    if allow_increase or not added:
        return
    listed = sorted(added)
    sample = "、".join(listed[:5]) + (" …" if len(listed) > 5 else "")
    raise BaselineIncreaseRefused(
        f"✗ RATCHET-INCREASE-REFUSED {name}: 基线外新增 {len(listed)} 条（{sample}），"
        f"名单只允许收紧；确需扩名单请显式加 --allow-increase")
