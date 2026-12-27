#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.kernel.category import (
    category_seed_dict_map,
    iter_scenes_category_slugs,
    validate_category_slugs,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="scenes/*/scene.json 分类 slug 门禁（Issue #3796）")
    parser.add_argument("--dir", default=str(REPO_ROOT / "scenes"),
                        help="scenes 目录（默认 <repo>/scenes）")
    parser.add_argument("--allow-missing", action="store_true", dest="allow_missing",
                        help="scenes 目录缺失时显式降级（默认输出 WARNING，二者都退出 0）")
    args = parser.parse_args(argv)

    scenes_dir = str(Path(args.dir).resolve())
    if not Path(scenes_dir).is_dir():
        detail = (f"[check_category_slugs] scenes dir not found: {scenes_dir} "
                  f"(grape-skills 下发目录未随仓携带，Issue #3796)")
        if args.allow_missing:
            print(f"{detail} — skipped via --allow-missing (degraded, gate has no scenes input)")
        else:
            print(f"{detail} — WARNING: gate skipped without --allow-missing; pass "
                  f"--dir <grape-skills>/scenes (or a checkout of it) to actually gate",
                  file=sys.stderr)
        return 0

    dict_map = category_seed_dict_map()
    slugs_by_scene = iter_scenes_category_slugs(scenes_dir)
    if not slugs_by_scene:
        print(f"[check_category_slugs] no scene.json with category found under {scenes_dir} — pass")
        return 0

    failed = False
    for scene_name, slugs in slugs_by_scene.items():
        unknown = validate_category_slugs(slugs, dict_map)
        if not unknown:
            continue
        failed = True
        print(f"[check_category_slugs] FAIL {scene_name}/scene.json: "
              f"unknown category slug(s) {unknown} "
              f"(不在 CATEGORY_DICT_SEED 且无 LEGACY_CATEGORY_ALIASES 别名)")
    if failed:
        print("[check_category_slugs] 未知分类 slug 拦截：请迁移 scene.json 的 category 到 "
              "收敛后 slug（it-rd-* / operations / other-*），或在 kernel "
              "LEGACY_CATEGORY_ALIASES 增补过渡别名（Issue #3796）")
        return 1
    print(f"[check_category_slugs] {len(slugs_by_scene)} scene(s) category slugs all resolvable — pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
