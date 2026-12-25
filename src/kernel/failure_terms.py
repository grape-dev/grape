"""复审与评论共用的失败语义词表（Issue #6466）。

功能/断言/测试失败既是复审退回的拦截依据（review_format_gate），也是评论归属
缺陷类的语义依据（comment_semantic_routing）。同一词集分散维护会在演进中静默
漂移，因此把两者共有的词集中在此，由各处拼接自身特有的词。

英文词由调用方按词边界匹配，避免 debug 之类子串误命中；中文词按字面匹配。
"""
from __future__ import annotations

FAILURE_WORDS_EN = r"bug|crash|exception|regression|failed|failure"

FAILURE_WORDS_ZH = r"断言|测试|用例|失败|崩溃|缺陷|错误"