"""探针（未跟踪）：#1753 之外的评论引用块剥离修复（73e9b681c）——旧口径 vs 新口径对照。

旧口径（修复前）：prompt 里直接 json.dumps(note)[:1000]，引用块长度直接吃掉额度。
新口径（当前 HEAD）：_split_leading_quote_block 先剥开头连续 ">" 段 → 正文独享 4000。

本探针把 4 类真实评论形态喂给两套口径，逐条打印「用户正文是否进入 prompt」。
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "probe_quote.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from src.prompt_builder import _split_leading_quote_block, _clip_raw_text, _COMMENT_BODY_CHAR_LIMIT  # noqa: E402

USER_TEXT = "请把 QA 失败的那两条用例一起修掉，并把日志贴回来"
QUOTE_PLAIN = "\n".join("> 这是被回复的 bot 评论第 %d 行，很长很长……" % i for i in range(60))

# 形态 2：引用块里夹一段不带 ">" 的代码块（GitCode 引用的常见形态）
QUOTE_WITH_CODE = "\n".join(
    ["> bot 上一轮回复："] +
    ["> 背景第 %d 行" % i for i in range(40)] +
    ["> ```", "Traceback (most recent call last):", "  File x.py, line 1", "ValueError: boom", "> ```"] +
    ["> 后续第 %d 行" % i for i in range(40)]
)
CASES = {
    "1 纯文本长引用 + 正文": QUOTE_PLAIN + "\n" + USER_TEXT,
    "2 引用里夹代码块 + 正文": QUOTE_WITH_CODE + "\n" + USER_TEXT,
    "3 用户在正文开头引用错误日志": QUOTE_PLAIN + "\n" + USER_TEXT,
    "4 只有引用（纯转发）": QUOTE_PLAIN,
}

print("旧口径 = json.dumps(note)[:1000]；新口径 = 剥引用 + 正文 4000\n")
for name, note in CASES.items():
    old = json.dumps(note, ensure_ascii=False)[:1000]
    excerpt, body = _split_leading_quote_block(note)
    new = json.dumps(_clip_raw_text(body, _COMMENT_BODY_CHAR_LIMIT), ensure_ascii=False)
    print(f"== {name}")
    print(f"   原文字符 {len(note)}  引用摘要 {len(excerpt)} 字  正文 {len(body)} 字")
    print(f"   旧口径正文命中用户原话: {'是' if USER_TEXT in old else '否'}")
    print(f"   新口径正文命中用户原话: {'是' if USER_TEXT in new else '否'}")
    if USER_TEXT not in new:
        print(f"   新口径正文开头 120 字: {body[:120]!r}")
print("\n注：形态 2/4 用来验证「引用块内夹代码块」与「纯引用回退」两个边界。")
for _f in ("data/probe_quote.db",):
    if os.path.exists(_f):
        os.remove(_f)
print("探针库已清理")