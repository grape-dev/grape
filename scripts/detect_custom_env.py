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

# ---- 平台注入/保留：与 src/kernel/scene_custom_env.py 保持同口径 ----
_RESERVED_EXACT = {
    "PATH", "HOME", "USER", "USERNAME", "SHELL", "LANG", "LANGUAGE", "LC_ALL",
    "LC_CTYPE", "PWD", "OLDPWD", "HOSTNAME", "HOST", "TERM", "TMPDIR", "TMP",
    "TEMP", "EDITOR", "VISUAL", "SHLVL", "PS1", "OSTYPE", "MACHTYPE", "LOGNAME",
    "MAIL", "WINDIR", "SYSTEMROOT", "COMSPEC", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "REPO_FULL_NAME", "ACCOUNT", "BOT_USERNAME",
    "ISSUE_NUMBER", "AGENT_NAME", "PR_NUMBER", "GIT_ASKPASS", "GRAPE_SERVER_URL",
    "GRAPE_WORK_BRANCH", "GRAPE_SCENE_ID", "GRAPE_SESSION_TOKEN", "GRAPE_CLI_MODE",
    "BOT_GITCODE_TOKEN", "USER_ID", "CONVERSATION_ID", "RUNTIME_SERVER_URL",
    # 平台运行期注入（event_pipeline / org / linked repos）
    "ORG_ISSUE_NUMBER", "DISPATCH_ID", "REPO_KEY", "REPO_IDENTITY_SOURCE",
    "GRAPE_ISSUE_ID", "GRAPE_ORG_ID", "ORG_ID", "CODEOWNERS",
}
_RESERVED_PREFIX = ("GRAPE_", "BOT_", "USER_", "DEVOPS_", "REPO_", "HUAWEICLOUD_SDK_")


def is_platform_key(name: str) -> bool:
    n = (name or "").strip()
    if not n:
        return True
    if n in _RESERVED_EXACT:
        return True
    return n.startswith(_RESERVED_PREFIX)


# ---- 规则召回 ----
_ROW_RE = re.compile(r"(?m)^\s*\|\s*`?([A-Z][A-Z0-9_]{2,})`?\s*\|\s*([^|\n]{0,80})")
_ASSIGN_RE = re.compile(r"(?m)^\s*(?:export\s+)?([A-Z][A-Z0-9_]{2,})=")
_PROSE_RE = re.compile(
    r"(?:name\s*=\s*`?([A-Z][A-Z0-9_]{2,})`?"
    r"|自定义配置[^\n]{0,40}?`([A-Z][A-Z0-9_]{2,})`"
    r"|(?:请填写|需要配置|必填|需配置)[^\n]{0,30}?`([A-Z][A-Z0-9_]{2,})`)"
)


def recall(text: str) -> dict[str, str]:
    """返回 {候选名: 表格说明}。"""
    cands: dict[str, str] = {}
    for m in _ROW_RE.finditer(text):
        cands.setdefault(m.group(1), m.group(2).strip()[:40])
    named = set()
    for m in _PROSE_RE.finditer(text):
        v = m.group(1) or m.group(2) or m.group(3)
        cands.setdefault(v, "")
        named.add(v)
    assigned = {m.group(1) for m in _ASSIGN_RE.finditer(text)}
    return {
        k: v
        for k, v in cands.items()
        if not is_platform_key(k) and (k not in assigned or k in named)
    }


# ---- 模型裁定 ----
PROMPT = """你是 Grape 平台的「场景自定义配置审查器」。
给定一个技能文档的候选变量与相关原文片段，判断哪些变量属于「用户必须在场景自定义配置里手工提供」的项。

保留（true）：
- 用户必须提供的业务参数/凭据（AK/SK、token、密码、主机 IP、外部服务地址、业务开关等）；
- 文档明确要求在「场景自定义配置」里添加的变量；
- 无默认值、无法由平台注入或其它变量派生的输入。

丢弃（false）：
- 平台注入变量（GRAPE_*/REPO_*/ACCOUNT/ISSUE_NUMBER/PR_NUMBER/AGENT_NAME/BOT_*/USER_*/DEVOPS_*）；
- 脚本内部赋值、临时变量、从命令输出解析的值；
- 有明确默认值且可选的环境变量；
- 示例数据里的变量；
- 枚举取值（机型/资源规格/区域代码/状态值）不是变量名，不要保留。

每条保留项还要给出「填什么」的提示（fill），用于输入框占位文案：
- fill 是名词短语，说明这个位置该填什么，不超过 22 个汉字；
- 不要带「请填入：」前缀，不要写具体值（不编造 AK/IP/密钥）；
- 地址/URL 类统一写「访问地址（http:// 开头）」或「访问地址（不含协议）」，同类技能口径必须一致；
- 例：HUAWEI_AK → "华为云 Access Key（AK）"；BLOG_HOST → "博客系统访问地址（http:// 开头）"；ECS_IP → "云服务器公网 IP"。

必须只输出 JSON：{"keep":[{"name":"VAR","fill":"不超过22字的填写提示"}],"drop_note":"不超过30字"}
全部丢弃也要输出 {"keep":[],"drop_note":"..."}，不得返回空内容。"""


def _llm(prompt: str, *, model: str, base: str, key: str, timeout: int = 120) -> dict:
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 1500,
        }
    ).encode()
    req = urllib.request.Request(
        base, data=body, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode())
    return data


def judge(rel: str, cands: dict[str, str], text: str, *, model: str, base: str, key: str) -> dict:
    ctx: list[str] = []
    for name in cands:
        for line in text.splitlines():
            if name in line:
                ctx.append(line.strip()[:150])
    prompt = PROMPT + f"\n\n候选：{', '.join(cands)}\n\n文档片段：\n" + "\n".join(ctx[:50])[:3500]
    t0 = time.time()
    out: dict = {}
    for attempt in range(2):
        try:
            data = _llm(prompt, model=model, base=base, key=key)
            content = data["choices"][0]["message"]["content"] or ""
            m = re.search(r"\{.*\}", content, re.S)
            out = json.loads(m.group(0)) if m else {"keep": [], "drop_note": "non-json", "raw": content[:120]}
        except Exception as exc:  # noqa: BLE001
            out = {"keep": [], "drop_note": f"error: {exc}"[:80]}
        # 空内容/解析失败 → 重试一次（模型偶发不吐 JSON）
        if "keep" in out and out.get("drop_note") != "non-json" and "error" not in str(out.get("drop_note", "")):
            break
    # 后处理：平台键 + 名称合法性
    kept = []
    for item in out.get("keep", []):
        name = str((item or {}).get("name") or "").strip()
        if not name or not re.match(r"^[A-Z][A-Z0-9_]*$", name) or is_platform_key(name):
            continue
        fill = str(item.get("fill") or item.get("why") or "").strip()[:26]
        if not fill:
            fill = f"{name} 的值"
        kept.append({"name": name, "fill": fill, "placeholder": f"请填入：{fill}"})
    return {
        "skill": rel,
        "candidates": list(cands),
        "keep": kept,
        "drop_note": out.get("drop_note", ""),
        "ms": round((time.time() - t0) * 1000),
    }


# ---- IO ----
def load_key() -> tuple[str, str]:
    key = os.environ.get("OPENAI_API_KEY") or os.environ.get("OPENGW_API_KEY") or ""
    base = os.environ.get("OPENAI_BASE_URL") or "https://opengw.clouddeveloper.club/v1/chat/completions"
    if not key:
        cfg = Path(os.path.expanduser("~/.hermes/config.yaml"))
        if cfg.exists():
            text = cfg.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"api_key:\s*(sk-[\w\-]+)", text)
            key = m.group(1) if m else ""
            mb = re.search(r"base_url:\s*(\S+)", text)
            if mb:
                base = mb.group(1).rstrip("/") + "/chat/completions"
    return key, base


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skills-root", default=".grape/skills")
    ap.add_argument("--out", default="ai_detect.jsonl")
    ap.add_argument("--report", default="", help="汇总已有 jsonl，不再扫描")
    ap.add_argument("--model", default=os.environ.get("DETECT_MODEL", "deepseek-v4.1-flash-1017"))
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

    key, base = load_key()
    if not key:
        print("缺少模型 key（OPENAI_API_KEY / OPENGW_API_KEY / ~/.hermes/config.yaml）", file=sys.stderr)
        return 2

    results = []
    with cf.ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
        futs = {
            ex.submit(judge, rel, cands, text, model=args.model, base=base, key=key): rel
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