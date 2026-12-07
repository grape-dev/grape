"""chat 空 result_text 兜底文案回归测试（2026-12-03 部署事故，源级守卫）。

背景：codearts-acp 等 ACP 引擎「只出思考、不出正文」的轮次以
completed + result_text="" 收尾；chat.py 三处兜底此前写死 "Done"，用户误以为
模型真的回了 done（根因在引擎侧会话不产出 agent_message_chunk，见部署事故
报告；本守卫只锁体验层：空结果不得冒充模型答复）。

约定：三处兜底统一引用 `_EMPTY_RESULT_TEXT`，禁止回退 `"Done"` 字面量。
源级守卫（inspect 文本比对）即可覆盖——行为级端到端需要整套任务链 mock，
收益不成比例。
"""
import os

_REPO = os.path.join(os.path.dirname(__file__), "..", "..")
_CHAT = os.path.join(_REPO, "src", "domains", "runtime", "routes", "chat.py")


def test_empty_result_fallback_is_not_done():
    with open(_CHAT, encoding="utf-8") as _chat_f:
        src = _chat_f.read()
    # 三处兜底字面量必须已替换
    assert 'final_text = "Done"' not in src, "空结果兜底不得写死 \"Done\""
    assert '_final_text = "Done"' not in src, "空结果兜底不得写死 \"Done\""
    # 统一常量：1 处定义 + 3 处使用
    assert src.count('_EMPTY_RESULT_TEXT') >= 4
    # 常量语义明确：指向引擎未产出正文，而非成功答复
    m = [ln for ln in src.splitlines() if ln.strip().startswith("_EMPTY_RESULT_TEXT =")]
    assert m and "Done" not in m[0].split("=", 1)[1], "兜底文案不得是 \"Done\""
