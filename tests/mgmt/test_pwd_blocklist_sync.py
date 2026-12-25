import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
PRODUCT = ROOT / "src" / "api" / "frontend" / "shell" / "js" / "pwd-blocklist.js"
REGISTER_HTML = ROOT / "src" / "api" / "frontend" / "shell" / "register.html"

HEADER = (
    "// 自动生成：与后端 src/domains/mgmt/auth/password.py _WEAK_PASSWORDS 同源（后端更新后须重新生成，scripts/gen-pwd-blocklist.py）\n"
    "// 勿手改\n"
)


def _expected_content() -> str:
    from src.domains.mgmt.auth.password import _WEAK_PASSWORDS
    words = sorted(_WEAK_PASSWORDS)
    return (
        HEADER
        + "window.PWD_BLOCKLIST = new Set(" + json.dumps(words) + ");\n"
        + "// 唯一谓词（复核 #3 收敛，2026-10-28）：所有前端密码入口（注册/改密/设密/忘记密码）\n"
        + "// 统一消费本函数，不得在各调用点散落 PWD_BLOCKLIST.has 拷贝——判断逻辑单点定义，\n"
        + "// 数据单源（本文件），消费面变更只需改调用点、名单变更只需重跑生成器。\n"
        + "window.isWeakPassword = function (p) {\n"
        + "  return !!(p && window.PWD_BLOCKLIST && window.PWD_BLOCKLIST.has(String(p).trim().toLowerCase()));\n"
        + "};\n"
        + "// 最短长度常量（C 家族收敛，2026-10-28）：与后端 check_password_strength 的下限同源，\n"
        + "// 前端散落的 length<8 / length>=8 硬编码统一消费本常量——后端调下限时重跑生成器即全端同步。\n"
        + "window.PWD_MIN_LEN = 8;\n"
        + "window.isPwdTooShort = function (p) {\n"
        + "  return !p || String(p).length < window.PWD_MIN_LEN;\n"
        + "};\n"
    )


def test_pwd_blocklist_js_in_sync_with_backend():
    assert PRODUCT.exists(), "pwd-blocklist.js 缺失：运行 scripts/gen-pwd-blocklist.py 生成"
    actual = PRODUCT.read_text(encoding="utf-8")
    expected = _expected_content()
    assert actual == expected, (
        "pwd-blocklist.js 与后端 _WEAK_PASSWORDS 不同步：请运行 "
        "scripts/gen-pwd-blocklist.py 重新生成，并 bump register.html 的 ?v="
    )


def test_register_html_references_blocklist_without_inline_copy():
    html = REGISTER_HTML.read_text(encoding="utf-8")
    assert "pwd-blocklist.js" in html, "register.html 未引用 pwd-blocklist.js"
    inline = re.search(r"PWD_BLOCKLIST\s*=\s*new Set\s*\[", html)
    assert not inline, "register.html 内联定义了 PWD_BLOCKLIST（第二真源），必须移除"
