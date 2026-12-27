#!/usr/bin/env python3
"""qa-verdict/v1 分项校验。用法:
    check_verdict.py --requirement {requirement.json} --verdict {verdict.json}

规则：result 必须是 PASS / REJECT / CONDITIONAL 之一（其他取值一律退出 1，不许当 PASS
放行）；deliverables 必须逐项覆盖 requirement.deliverables[]；总 result 取最差项
（任一交付项 pass=false 时总 result 不得为 PASS）；缺项或总 PASS 矛盾 → 退出 1，
合规 → 退出 0。仅使用 Python 标准库。requirement 缺 deliverables[] 时降级为
单交付项校验并在输出 notes 写明，不误判。
"""
import argparse
import json
import sys

RESULT_ENUM = ("PASS", "REJECT", "CONDITIONAL")


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def requirement_ids(req):
    if not isinstance(req, dict):
        return []
    items = req.get("deliverables")
    if not isinstance(items, list):
        return []
    ids = []
    for item in items:
        if isinstance(item, dict) and item.get("id") is not None:
            ids.append(str(item["id"]))
        elif isinstance(item, str) and item:
            ids.append(item)
    return ids


def verdict_map(ver):
    mapping = {}
    items = ver.get("deliverables") if isinstance(ver, dict) else None
    for item in items or []:
        if isinstance(item, dict) and item.get("id") is not None:
            mapping[str(item["id"])] = item
    return mapping


def main():
    parser = argparse.ArgumentParser(description="校验 qa-verdict 分项覆盖与总结果")
    parser.add_argument("--requirement", required=True, help="requirement JSON（含 deliverables[]）")
    parser.add_argument("--verdict", required=True, help="qa-verdict JSON（含 deliverables[] 与 result）")
    args = parser.parse_args()

    try:
        req = load(args.requirement)
        ver = load(args.verdict)
    except (OSError, ValueError) as exc:
        print("[check_verdict] ERROR 读取失败: %s" % exc)
        return 1

    errors = []
    notes = []
    req_ids = requirement_ids(req)
    vmap = verdict_map(ver)
    result = str(ver.get("result") or "").upper() if isinstance(ver, dict) else ""

    if result not in RESULT_ENUM:
        errors.append("result 必须是 %s 之一，当前 %r" % ("/".join(RESULT_ENUM),
                                                        result or "<none>"))

    if not req_ids:
        notes.append("requirement.deliverables[] 缺失，降级为单交付项校验（不校验覆盖）")
    else:
        missing = [i for i in req_ids if i not in vmap]
        if missing:
            errors.append("缺交付项: %s（requirement 要求 %s）" % (
                ",".join(missing), ",".join(req_ids)))

    if not vmap:
        errors.append("verdict.deliverables[] 为空，无法分项归因")

    invalid = [i for i, d in vmap.items() if d.get("pass") not in (True, False)]
    if invalid:
        errors.append("交付项 pass 非布尔: %s" % ",".join(invalid))

    failing = [i for i, d in vmap.items() if d.get("pass") is False]
    if failing and result == "PASS":
        errors.append("总 result=PASS 但存在未通过交付项: %s，总结果须取最差项" % ",".join(failing))

    if result == "PASS" and any(d.get("pass") is not True for d in vmap.values()):
        errors.append("总 result=PASS 但并非所有交付项 pass=true，总结果须取最差项")

    for note in notes:
        print("[check_verdict] NOTE %s" % note)
    if errors:
        for err in errors:
            print("[check_verdict] ERROR %s" % err)
        print("[check_verdict] FAIL result=%s deliverables=%s" % (
            result or "<none>", ",".join(vmap) or "<none>"))
        return 1

    print("[check_verdict] OK result=%s deliverables=%s" % (
        result or "<none>", ",".join(vmap) or "<none>"))
    return 0


if __name__ == "__main__":
    sys.exit(main())