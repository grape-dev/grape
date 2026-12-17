#!/usr/bin/env python3
"""棘轮计数的公共口径：漂移自检与「只许收紧」的基线更新守卫。

三支棘轮（async_blocking / undefined_names / f811）与 tests/runtime 的 quarantine
清单都遵循同一条规则：基线是**当前实际计数**的快照，实测与基线不等就是基线与代码
脱节，必须显式刷新，而不是笼统报「门禁红」。基线陈旧时门禁只会说「新增 N 处」，
把基线漂移误报成本任务引入的违规 —— 这正是 Issue #5177 反馈的现场。

刷新同样需要守卫：`--update-baseline` 默认只在实测下降时允许（收紧），实测上升
必须额外带 `--allow-increase` 显式确认，避免「跑一次 --update 就把新增违规记进
基线」——抬升基线等于豁免，事后无人能分辨哪一处是新增。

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