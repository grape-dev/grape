"""用真实 issue 评论回放：旧口径（json.dumps(note)[:1000]）vs 新口径（剥引用+正文优先）。

数据源：huawei-developers/aishell-dsh-plugins issue #1 的真实评论（只读 API）。
"""
import json
import os
import re
import urllib.request

TOK = os.environ["TOK"]
OWNER, REPO, NUM = "huawei-developers", "aishell-dsh-plugins", "1"
BASE = f"https://api.gitcode.com/api/v5/repos/{OWNER}/{REPO}"

import sys

sys.path.insert(0, "/root/grape-oss")
from src.prompt_builder import (  # noqa: E402
    _COMMENT_BODY_CHAR_LIMIT, _split_leading_quote_block, build_devops_agent_prompt)


def get(url):
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": TOK})
    return json.load(urllib.request.urlopen(req, timeout=120))


notes = get(f"{BASE}/issues/{NUM}/comments?per_page=100")
print(f"真实评论数: {len(notes)}\n")

for n in notes:
    body_raw = n.get("body") or n.get("note") or ""
    author = (n.get("user") or {}).get("login") or "?"
    if not body_raw.strip():
        continue
    # 旧口径
    old_seg = json.dumps(body_raw, ensure_ascii=False)[:1000]
    # 新口径
    excerpt, clipped_src = _split_leading_quote_block(body_raw)
    new_seg = json.dumps(clipped_src[:_COMMENT_BODY_CHAR_LIMIT], ensure_ascii=False)

    # 取「用户正文首行」作为探针（引用块之后第一段非空行）
    lines = body_raw.splitlines()
    probe = ""
    for l in lines[len(lines) - len(clipped_src.splitlines()):] if clipped_src.splitlines() else lines:
        s = l.strip()
        if s and not s.startswith(">") and not s.startswith("[@"):
            probe = s[:40]
            break
    if not probe:
        probe = clipped_src.strip().splitlines()[-1][:40] if clipped_src.strip() else ""

    real_evt = {"type": "issue_comment", "repository": f"{OWNER}/{REPO}",
                "repo_key": f"gitcode:{OWNER}/{REPO}", "issue_id": NUM,
                "payload": {"object_attributes": {"note": body_raw, "iid": NUM}}}
    prompt = build_devops_agent_prompt(real_evt, [], "sess", [], runtime_id=0, agent_type="coding")
    print(f"--- id={n.get('id')} author={author} len={len(body_raw)} 引用行="
          f"{sum(1 for l in lines if l.lstrip().startswith('>'))}")
    print(f"    探针(正文首行前40字): {probe!r}")
    print(f"    旧口径  Comment段={len(old_seg)} 含正文={probe in old_seg if probe else '-'}")
    print(f"    新口径  Comment段={len(new_seg)} 含正文={probe in prompt if probe else '-'}"
          f" | 引用摘要={len(excerpt)}")