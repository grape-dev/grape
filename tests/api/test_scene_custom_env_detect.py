"""场景自定义配置识别：契约召回 / 名称解析 / 返回结构 守卫测试。

不调模型（_judge 打桩），只守三类易回归的点：
1. detect() 返回 4 元组（items, skipped, trace, warnings）——曾因返回 2 元组导致路由 502；
2. 节点只写技能名（无 skill_id）时按名称解析，不跳过；
3. 脚本内赋值的变量归入 skipped(internal)，不进 required。
"""
from __future__ import annotations

import src.domains.mgmt.pipeline_config as pipeline_config
import src.domains.mgmt.scene_env_detect as detect_mod


_DEPLOY_MD = """# 云部署
| `HUAWEICLOUD_SDK_AK` / `HUAWEICLOUD_SDK_SK` | 华为云凭证 | hcloud 认证 |
```bash
APP_ARCH="amd64"
DL_URL="https://example/${APP_ARCH}.tar.gz"
HC_PROFILE="task-$$"
curl "http://$ECS_IP:5000/"
```
"""


def test_detect_returns_four_tuple_and_resolves_name_only_nodes(monkeypatch):
    monkeypatch.setattr(
        pipeline_config,
        "get_pipeline_config",
        lambda *a, **k: {"nodes": [
            {"id": "vod", "skill": "vod-cli"},
            {"id": "sre", "skill": "deploy-cli"},
        ]},
    )
    monkeypatch.setattr(detect_mod, "_resolve_skill_id_by_name",
                        lambda name, user_id=None: {"vod-cli": 44, "deploy-cli": 56}.get(name, 0))
    monkeypatch.setattr(detect_mod, "_skill_text",
                        lambda sid: ("deploy-cli", "deploy-cli", _DEPLOY_MD if sid == 56 else ""))
    monkeypatch.setattr(detect_mod, "_judge", lambda *a, **k: {"required": [], "demoted": []})

    items, skipped, trace, warnings = detect_mod.detect("s1", "gitcode:o/r", user_id=1)

    assert isinstance(trace, dict) and trace["skills"] == 2
    # 技能引用凭据类变量 → 直接进配置行（不再出提示）
    names = {i["name"] for i in items}
    assert {"HUAWEICLOUD_SDK_AK", "HUAWEICLOUD_SDK_SK"} <= names, names
    assert all(i.get("example") for i in items), [i for i in items if not i.get("example")]
    assert warnings == []
    internal = {s["name"] for s in skipped if s["kind"] == "internal"}
    assert {"APP_ARCH", "DL_URL", "HC_PROFILE"} <= internal, internal


def test_recall_keeps_documented_contract_only():
    md = "| `HUAWEI_AK` | 华为云 AK | 场景自定义配置添加 |\n临时变量 `LOOP_IDX` 由脚本赋值。\nLOOP_IDX=0\n"
    cands = detect_mod.recall_candidates(md)
    assert "HUAWEI_AK" in cands
    # LOOP_IDX 被赋值定义，应判定为平台/内部而不是"没有出现"
    kinds = {x["name"]: x["kind"] for x in detect_mod._classify_other(md, cands, {"HUAWEI_AK"})}
    assert kinds["LOOP_IDX"] in ("internal", "platform")


def test_credential_rows_get_specific_placeholder(monkeypatch):
    """模型给的 fill 为空或「X 的值」时，凭据类变量必须回退到固定文案。"""
    monkeypatch.setattr(
        pipeline_config, "get_pipeline_config",
        lambda *a, **k: {"nodes": [{"id": "sre", "skill": "deploy-cli"}]},
    )
    monkeypatch.setattr(detect_mod, "_resolve_skill_id_by_name", lambda name, user_id=None: 56)
    monkeypatch.setattr(detect_mod, "_skill_text", lambda sid: ("deploy-cli", "deploy-cli", _DEPLOY_MD))
    monkeypatch.setattr(detect_mod, "_configured_providers", lambda uid: set(), raising=False)
    monkeypatch.setattr(detect_mod, "_judge", lambda *a, **k: {"required": [
        {"name": "HUAWEICLOUD_SDK_AK", "fill": ""},
        {"name": "HUAWEICLOUD_SDK_SK", "fill": "HUAWEICLOUD_SDK_SK 的值"},
    ], "demoted": []})

    items, _, _, _ = detect_mod.detect("s1", "gitcode:o/r", user_id=1)
    by = {i["name"]: i for i in items}
    assert by["HUAWEICLOUD_SDK_AK"]["placeholder"] == by["HUAWEICLOUD_SDK_AK"]["fill"]
    assert "的值" not in by["HUAWEICLOUD_SDK_AK"]["placeholder"]
    assert "的值" not in by["HUAWEICLOUD_SDK_SK"]["placeholder"]


def test_declared_vars_take_priority(monkeypatch):
    """技能页声明的自定义变量优先：直接成行，不调用模型。"""
    monkeypatch.setattr(
        pipeline_config, "get_pipeline_config",
        lambda *a, **k: {"nodes": [{"id": "qa", "skill": "regression-gate", "skill_id": 84}]},
    )
    monkeypatch.setattr(detect_mod, "_skill_text", lambda sid: ("regression-gate", "regression-gate", "plain text"))
    monkeypatch.setattr(detect_mod, "_declared_vars", lambda sid: [
        {"name": "RG_TASK_TYPE", "desc": "回归任务类型", "example": "PR 订阅"},
        {"name": "VODTOKEN", "desc": "Grape 用户 API key"},
    ])
    called = {"n": 0}

    def _boom(*a, **k):
        called["n"] += 1
        return {"required": [], "demoted": []}

    monkeypatch.setattr(detect_mod, "_judge", _boom)

    items, _, trace, _ = detect_mod.detect("s1", "gitcode:o/r", user_id=1)
    by = {i["name"]: i for i in items}
    assert set(by) == {"RG_TASK_TYPE", "VODTOKEN"}
    assert by["RG_TASK_TYPE"]["fill"] == "回归任务类型"
    assert by["RG_TASK_TYPE"]["source"] == "declared"
    assert called["n"] == 0 and trace.get("declared_hits") == 1
