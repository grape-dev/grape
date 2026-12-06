"""场景自定义配置项识别：规则召回 + 模型裁定。

用法：
  # 全库扫描（有候选才调模型），产出 jsonl
  python scripts/detect_custom_env.py --skills-root .grape/skills --out ai_detect.jsonl

  # 只做规则召回，不调模型（排查用）
  python scripts/detect_custom_env.py --skills-root .grape/skills --recall-only

  # 汇总已有 jsonl
  python scripts/detect_custom_env.py --report ai_detect.jsonl

设计：见 docs/scene-custom-env-ai-detect.md
  - 召回只认「变量表格行」「显式 name=VAR / 场景自定义配置…`VAR` / 请填写…`VAR`」
  - 排除平台保留名、技能内 `VAR=` 赋值（除非正文点名）
  - 模型只对候选做裁定，输出 keep[{name,why}]，why 可直接做 placeholder
  - 后处理：剔除平台运行期注入键 + 名称合法性/保留名复核
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

# ---- 复用运行时实现（召回正则 / 平台名单 / PROMPT / 裁定）----
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.domains.mgmt.scene_env_detect import (  # noqa: E402
    _PROMPT as PROMPT,
    _judge,
    _is_platform as is_platform_key,
    recall_candidates as recall,
)


def judge(rel: str, cands: dict[str, str], text: str) -> dict:
    """与运行时同一个裁定实现，避免脚本与线上口径漂移。"""
    t0 = time.time()
    stats: dict = {}
    out = _judge(text, cands, skill_label=rel, stats=stats) or {}
    kept = []
    for item in out.get("required") or []:
        name = str((item or {}).get("name") or "").strip()
        if not name or not re.match(r"^[A-Z][A-Z0-9_]*$", name) or is_platform_key(name):
            continue
        fill = str(item.get("fill") or "").strip()[:26]
        kept.append({"name": name, "fill": fill or name,
                     "placeholder": item.get("placeholder") or (fill or name)})
    return {
        "skill": rel,
        "candidates": list(cands),
        "keep": kept,
        "drop_note": "",
        "ms": round((time.time() - t0) * 1000),
        "llm_calls": stats.get("llm_calls", 0),
        "llm_errors": stats.get("llm_errors", 0),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skills-root", default=".grape/skills")
    ap.add_argument("--out", default="ai_detect.jsonl")
    ap.add_argument("--report", default="", help="汇总已有 jsonl，不再扫描")
    ap.add_argument("--model", default="", help="已弃用：模型走平台 hermes 配置")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--recall-only", action="store_true")
    args = ap.parse_args(argv)

    if args.report:
        rows = [json.loads(l) for l in Path(args.report).read_text(encoding="utf-8").splitlines() if l.strip()]
        hits = [r for r in rows if r.get("keep")]
        print(f"技能 {len(rows)} 个｜判定有必填项 {len(hits)} 个｜全丢弃 {len(rows) - len(hits)} 个")
        for r in hits:
            print(f"  {r['skill']}: " + ", ".join(f"{k['name']}[{k.get('placeholder','')}]" for k in r["keep"]))
        return 0

    root = Path(args.skills_root)
    files = sorted(root.rglob("SKILL.md"))
    items: list[tuple[str, dict[str, str], str]] = []
    for f in files:
        text = f.read_text(encoding="utf-8", errors="replace")
        cands = recall(text)
        if cands:
            items.append((f.relative_to(root).as_posix(), cands, text))

    print(f"SKILL.md {len(files)} 个｜有候选 {len(items)} 个｜无候选 {len(files) - len(items)} 个")
    if args.recall_only:
        for rel, cands, _ in items:
            print(f"  {rel}: {', '.join(cands)}")
        return 0

    results = []
    with cf.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
        futs = {
            ex.submit(judge, rel, cands, text): rel
            for rel, cands, text in items
        }
        for i, fut in enumerate(cf.as_completed(futs), 1):
            row = fut.result()
            results.append(row)
            print(f"[{i}/{len(futs)}] {row['skill']} -> {len(row['keep'])} 项")

    out = Path(args.out)
    out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in results) + "\n", encoding="utf-8")
    print(f"已写出 {out}（{len(results)} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())