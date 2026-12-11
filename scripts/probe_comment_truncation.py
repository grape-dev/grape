"""验证：issue_comment 的 prompt 里，用户正文是否会被引用块挤出 1000 字符窗口。

用真实函数 build_devops_agent_prompt，构造与报障完全同形的 note：
GitCode「回复」把被回复的 bot 评论以 "> " 引用形式放在 body 最前，用户自己的话在最后。
"""
import json
import os
import sys

sys.path.insert(0, "/root/grape-oss")

from src.prompt_builder import build_devops_agent_prompt  # noqa: E402


def make_note(bot_chars: int, user_text: str) -> str:
    quoted = "\n".join("> " + "bot 上一轮回答 " + "x" * 60 for _ in range(bot_chars // 70))
    return quoted + "\n\n" + user_text


def run(note: str, label: str, user_text: str):
    evt = {
        "type": "issue_comment",
        "repository": "huawei-developers/aishell-dsh-plugins",
        "repo_key": "gitcode:huawei-developers/aishell-dsh-plugins",
        "issue_id": "1",
        "payload": {"object_attributes": {"note": note, "iid": 1}},
    }
    prompt = build_devops_agent_prompt(evt, [], "sess-x", [], runtime_id=0, agent_type="coding")
    comment_seg = ""
    for line in prompt.splitlines():
        if line.startswith("Comment: "):
            comment_seg = line
            break
    print(f"\n=== {label} ===")
    print("note 长度:", len(note), "| prompt 长度:", len(prompt))
    print("Comment 段长度:", len(comment_seg))
    print("用户原文是否出现在 Comment 段:", user_text in comment_seg)
    print("用户原文是否出现在整段 prompt:", user_text in prompt)
    print("Comment 段尾部:", repr(comment_seg[-70:]))


user = "show me the .svg or the .png"
run(make_note(5000, user), "bot 引用 5000 字符 + 用户正文", user)
run(make_note(900, user), "bot 引用 900 字符 + 用户正文", user)
run(make_note(0, user), "无引用 + 用户正文", user)