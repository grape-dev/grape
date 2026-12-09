# -*- coding: utf-8 -*-
"""Issue #5220 / #6267 共用测试 helper：在途同根因候选 reader 与反馈正文构造。

抽取自 ``test_issue_5220_inflight_root_cause.py``，供归并通知全限定（#6267）
回归用例复用，避免两处逐字重复。
"""


def _reader(open_prs=None, siblings=None, title="", body=""):
    def _read(repo_key, issue_number, window_seconds):
        return {"title": title, "body": body,
                "open_prs": open_prs or [], "siblings": siblings or []}
    return _read


def _feedback_body(skill="grape-skill-coding", category="workflow", n=402,
                   text="coding-cli 注入基址 301/HTML 排障"):
    return (f"## 用户反馈\n\n- 后台 id：{n}\n"
            f"- 提交人：Agent 反馈（source=agent，skill={skill}，category={category}）\n"
            f"- 原文：{text}\n")