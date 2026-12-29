"""Issue #7518：反馈 → Issue 建单链路中文 title/body 逐字符保真（两个入口）。

字节边界取证结论：Python 侧（落库参数 / 中性载荷 / JSON 出网）全程 UTF-8，不转码；
能把 CJK 逐字符换成 0x3F 的是服端字符集转码（连接 utf8mb4 + 表 latin1）。本用例锁定
两条入口（agent feedback / IM-user feedback）从反馈行 → 出网载荷 → 回读的逐字符一致，
并验证回读被降级时可见失败、不静默当成功。
"""
import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from unittest import mock

from src.kernel.session_manager import db, db_lock
import src.api.feedback_issue_converter as conv

CN_TITLE = "飞书反馈：登录后页面空白，控制台报错"
CN_BODY = "## 现象\n用户登录后主页面白屏，中文文案全部缺失。\n复现步骤：\n1. 打开首页\n2. 点击登录"


def _insert(source="agent", title=CN_TITLE, description=CN_BODY,
            repo_key="gitcode:o/r", skill_scope="repo", skill_name="repo-sk",
            task_id="", username=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO user_feedback "
            "(user_id, username, category, title, description, repo_key, status, source, "
            "task_id, skill_id, skill_name, skill_scope, issue_url, issue_number, "
            "converted_at, is_deleted, agent_type, fail_summary, event_seq, issue_id, "
            "feedback_kind) "
            "VALUES (?,?,?,?,?,?,'open',?,?,?,?,?,?,?,NULL,?,?,?,?,?,?)",
            (0, username, "bug", title, description, repo_key, source,
             task_id, 0, skill_name, skill_scope, "", "",
             0, "coding", "sum", 0, None, ""))
        db.commit()
        return c.lastrowid


def _cleanup(*fids):
    with db_lock:
        for f in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (f,))
        db.commit()


def _fake_module(seen=None, readback=None):
    """provider 桩：POST 记录载荷并回单号；GET 区分列表探测与单条回读。

    readback="echo" 时回读原样回显刚提交的 title/body（模拟“服端保存无损”）。
    """
    class _Mod:
        API_BASE = "https://example.invalid/api/v5"

        @staticmethod
        def request(method, url, token, payload=None):
            if method == "POST":
                if seen is not None:
                    seen["post"] = dict(payload or {})
                return {"number": 42}
            if method == "GET" and "state=" in url:
                return []
            if readback == "echo" and seen and "post" in seen:
                return {"title": seen["post"].get("title"),
                        "body": seen["post"].get("body")}
            return dict(readback or {})
    return _Mod()


def _run(fid, mod, translate=None):
    targets = mock.patch.object(conv, "_repo_target",
                                return_value=("gitcode", "o", "r")), \
        mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
        mock.patch.object(conv, "_provider_module", return_value=mod)
    patches = [t for t in targets]
    if translate is not None:
        patches.append(mock.patch("src.domains.runtime.vcs.providers.translate_inbound",
                                  side_effect=translate))
    for p in patches:
        p.start()
    try:
        conv.convert_pending_feedback(limit=10)
        with db_lock:
            return db.execute(
                "SELECT issue_url, issue_number, conversion_state, handler_remark "
                "FROM user_feedback WHERE id=?", (fid,)).fetchone()
    finally:
        for p in reversed(patches):
            p.stop()


def test_agent_feedback_chinese_roundtrip_exact():
    """agent 反馈入口：中文 title/body 出网逐字符一致，回读一致才回写成功。"""
    fid = _insert(source="agent", task_id="t-7518-a")
    seen = {}
    mod = _fake_module(seen=seen, readback="echo")
    try:
        row = _run(fid, mod, translate=lambda p, r, o, n, c: dict(n))
        assert seen["post"]["title"] == CN_TITLE
        assert CN_BODY in seen["post"]["body"]
        assert row[0].endswith("/42") and row[2] in (None, "")
    finally:
        _cleanup(fid)


def test_im_user_feedback_chinese_roundtrip_exact():
    """IM/user 反馈入口：同一中文保真口径。"""
    fid = _insert(source="user", username="feishu_u", task_id="")
    seen = {}
    mod = _fake_module(seen=seen, readback="echo")
    try:
        row = _run(fid, mod, translate=lambda p, r, o, n, c: dict(n))
        assert seen["post"]["title"] == CN_TITLE
        assert CN_BODY.splitlines()[0] in seen["post"]["body"]
        assert row[0].endswith("/42")
    finally:
        _cleanup(fid)


def test_readback_ascii_downgrade_is_visible_not_silent():
    """人为注入 ascii 降级（回读 CJK→'?'）：必须标 integrity_failed，不静默当成功。"""
    fid = _insert(source="agent", task_id="t-7518-b")
    downgraded = {"title": "[user feedback] ?????????", "body": "??? ???"}
    seen = {}
    mod = _fake_module(seen=seen, readback=downgraded)
    try:
        row = _run(fid, mod, translate=lambda p, r, o, n, c: dict(n))
        assert row[0].endswith("/42"), "单号必须写回，避免下一轮重复建单"
        assert row[2] == "integrity_failed"
        assert "readback mismatch" in (row[3] or "")
    finally:
        _cleanup(fid)


def test_provider_translation_ascii_downgrade_blocks_before_send():
    """人为在翻译层注入 ascii 降级：出网前失败，不发送损坏内容。"""
    fid = _insert(source="agent", task_id="t-7518-c")
    seen = {}
    mod = _fake_module(seen=seen)

    def _lossy(p, r, o, n, c):
        return {k: (v.encode("ascii", "replace").decode("ascii")
                    if isinstance(v, str) else v) for k, v in n.items()}

    try:
        row = _run(fid, mod, translate=_lossy)
        assert "post" not in seen, "损坏载荷不得出网"
        assert row[0] == "", "未建单，行保持待转换"
    finally:
        _cleanup(fid)