#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from frontend_bundle_source import digest8, inject_digest

REPO = Path(__file__).resolve().parents[1]
DEFAULT_DIST = REPO / "src" / "api" / "frontend" / "static-dist"
DEFAULT_SHELL = REPO / "src" / "api" / "frontend" / "shell"

PAGE_KEY = re.compile(r"/static-vue/viewjs/([\w.-]+\.js)\?v=([^\"'\s>]+)")
DIST_INJECT_HREF = re.compile(r"href=`/static-vue/assets/`\+\w+\+`\?v=([^`]+)`")
_ITEM = r"`[\w./-]+\.css`"
DIST_INJECT_LIST = re.compile(r"\[(" + _ITEM + r"(?:," + _ITEM + r")*)\]\.forEach")
DIST_INJECT_NAME = re.compile(r"`([\w./-]+\.css)`")
BAK_MARK = ".bak-"


class Check:
    def __init__(self, name: str):
        self.name = name
        self.ok = True
        self.env = False
        self.detail = ""
        self.hint = ""

    def fail(self, detail: str, hint: str = "") -> "Check":
        self.ok = False
        self.detail = detail
        self.hint = hint
        return self

    def env_fail(self, detail: str, hint: str = "") -> "Check":
        self.env = True
        return self.fail(detail, hint)

    def as_dict(self) -> dict:
        return {
            "check": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "hint": self.hint,
        }


def check_page_keys(dist: Path, shell: Path) -> Check:
    c = Check("page_key_binding")
    problems: list[str] = []
    keys = 0
    pages = sorted(shell.glob("*.html")) if shell.is_dir() else []
    if not pages:
        return c.fail(f"壳页目录无 *.html（{shell}）", "确认发布面壳页随包同步")
    for page in pages:
        for chunk, key in PAGE_KEY.findall(page.read_text(encoding="utf-8")):
            keys += 1
            target = dist / "viewjs" / chunk
            if not target.is_file():
                problems.append(f"{page.name}: {chunk} 产物缺失")
                continue
            expected = digest8(target)
            if key != expected:
                problems.append(
                    f"{page.name}: {chunk}?v={key} != 产物摘要 {expected}"
                )
    if keys == 0:
        return c.fail(
            f"未在 {len(pages)} 个壳页里匹配到任何 viewjs 键 —— 匹配规则失效，门禁会静默放行",
            "构建形态变化（键形态 / chunk 命名 / 页面模板）时同步本门禁的匹配规则",
        )
    if problems:
        return c.fail(
            f"{len(problems)}/{keys} 处键未绑定产物内容（旧 bundle 或未跑生成器）: "
            + "; ".join(problems[:8]),
            "重新整壳构建并跑 scripts/recompute_frontend_bundle_ratchet.py；"
            "禁止手写 ?v=、禁止单文件替换发版",
        )
    c.detail = f"{keys} 处键全部绑定产物摘要（{len(pages)} 个壳页）"
    return c


def check_inject_keys(dist: Path) -> Check:
    c = Check("inject_key_binding")
    problems: list[str] = []
    checked = 0
    for chunk in sorted((dist / "viewjs").glob("*.js")):
        text = chunk.read_text(encoding="utf-8", errors="replace")
        hrefs = DIST_INJECT_HREF.findall(text)
        if not hrefs:
            if "/static-vue/assets/" in text:
                problems.append(
                    f"{chunk.name}: 有 assets 注入引用但键形态不可识别（非 8 位十六进制？）"
                )
            continue
        listed = DIST_INJECT_LIST.search(text)
        if not listed:
            problems.append(f"{chunk.name}: 注入清单不可解析（构建契约变化需同步门禁）")
            continue
        names = DIST_INJECT_NAME.findall(listed.group(1))
        missing = [n for n in names if not (dist / "assets" / n).is_file()]
        if missing:
            problems.append(f"{chunk.name}: 注入产物缺失 {missing}")
            continue
        want = inject_digest(dist, names)
        for got in hrefs:
            checked += 1
            if got != want:
                problems.append(f"{chunk.name}: 注入 ?v={got} != 组摘要 {want}")
    if checked == 0:
        return c.fail(
            "未在产物 chunk 里校验到任何注入键 —— 注入形态变了而门禁没跟上，会静默放行",
            "构建契约变化时同步本门禁的注入匹配规则",
        )
    if problems:
        return c.fail(
            f"{len(problems)} 处注入键未绑定（旧 CSS 产物或未跑生成器）: "
            + "; ".join(problems[:8]),
            "重新整壳构建并跑 scripts/recompute_frontend_bundle_ratchet.py（注入键随构建产物变化）",
        )
    c.detail = f"{checked} 处注入键绑定组摘要"
    return c


def check_manifest_commit(dist: Path, repo: Path) -> Check:
    c = Check("manifest_commit")
    mf = dist / "bundle-manifest.json"
    if not mf.is_file():
        return c.fail(
            "产物缺 bundle-manifest.json（构建未产出源可溯的 manifest）",
            "用 app/vite.config.js 的 closeBundle 重新构建（npm run build）；"
            "旧构建链路产出的包不允许发布",
        )
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
    except Exception as exc:
        return c.fail(f"bundle-manifest.json 损坏: {exc}", "重新构建产物")
    commit = data.get("build_commit")
    if not commit:
        return c.fail(
            "bundle-manifest.json 无 build_commit（构建环境无 git）",
            "在 git 检出内构建；无源可溯的产物不允许发布",
        )
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", "HEAD", str(commit)],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return c.env_fail(
            "git 不可用（无法判定 build_commit 与 HEAD 的先后）", "安装 git 后重跑"
        )
    except subprocess.TimeoutExpired:
        return c.env_fail("git merge-base 超时", "重试；仍失败按环境错误排查 git 仓库状态")
    if r.returncode == 1:
        return c.fail(
            f"产物 build_commit={commit[:12]} 早于 HEAD（产物旧于源码，"
            f"同号键即同号旧 bundle）",
            "从当前源码整壳重建（npm run build + 生成器落键）后再出包",
        )
    if r.returncode != 0:
        return c.fail(
            f"产物 build_commit={commit[:12]} 不在本仓历史内: {r.stderr.strip()[:200]}",
            "manifest 与本仓不同源；从当前仓库重建后再出包",
        )
    c.detail = f"build_commit={commit[:12]} 不早于 HEAD"
    return c


def check_no_bak(dist: Path) -> Check:
    c = Check("no_bak_residue")
    hits = sorted(p.name for p in dist.rglob("*") if p.is_file() and BAK_MARK in p.name)
    if hits:
        return c.fail(
            f"产物目录存在 {len(hits)} 个 .bak-* 备份残留: " + ", ".join(hits[:8]),
            "发版前把备份移出 static-dist/viewjs（备份留在产物目录 = 同号两份 bundle 的温床）",
        )
    c.detail = "无 .bak-* 残留"
    return c


def run(dist: Path, shell: Path, repo: Path) -> list[Check]:
    return [
        check_page_keys(dist, shell),
        check_inject_keys(dist),
        check_manifest_commit(dist, repo),
        check_no_bak(dist),
    ]


def main() -> int:
    ap = argparse.ArgumentParser(description="Grape 前端发布门禁（Issue #7036）")
    ap.add_argument(
        "--dist-root",
        default=str(DEFAULT_DIST),
        help="前端产物根（默认 src/api/frontend/static-dist）",
    )
    ap.add_argument(
        "--shell-root",
        default=str(DEFAULT_SHELL),
        help="壳页目录（默认 src/api/frontend/shell）",
    )
    ap.add_argument(
        "--repo-root", default=str(REPO), help="源码仓根（build_commit 先后判定基准）"
    )
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args()

    dist, shell, repo = (
        Path(args.dist_root),
        Path(args.shell_root),
        Path(args.repo_root),
    )
    if not dist.is_dir():
        print(
            f"verify: 产物根不存在: {dist}（先构建：cd src/api/frontend/app && npm run build）",
            file=sys.stderr,
        )
        return 2
    if not (dist / "viewjs").is_dir():
        print(f"verify: 产物根缺 viewjs/（{dist}）", file=sys.stderr)
        return 2
    if not repo.is_dir():
        print(f"verify: 源码仓根不存在: {repo}", file=sys.stderr)
        return 2

    checks = run(dist, shell, repo)
    failed = [c for c in checks if not c.ok]

    if args.json:
        print(
            json.dumps(
                {
                    "dist": str(dist),
                    "shell": str(shell),
                    "pass": not failed,
                    "checks": [c.as_dict() for c in checks],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for c in checks:
            print(f"{'PASS' if c.ok else 'FAIL'}  {c.name:22s} {c.detail}")
            if not c.ok and c.hint:
                print(f"      ↳ {c.hint}")
        print(
            f"\n{'PASS' if not failed else 'FAIL'}: {len(checks) - len(failed)}/{len(checks)} 项通过"
            f"（dist={dist}）"
        )
    if any(c.env for c in failed):
        return 2
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
