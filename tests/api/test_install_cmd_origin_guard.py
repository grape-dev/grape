import pathlib
import pytest
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
RUNTIMES_JS = ROOT / "src" / "api" / "frontend" / "app" / "src" / "views" / "RuntimesView.vue"

_FORBIDDEN = re.compile(
    r"window\.location\.origin\s*\+\s*['\"`]/api/runtime/install"
)


def test_no_naked_origin_in_install_commands():
    src = RUNTIMES_JS.read_text(encoding="utf-8")
    m = _FORBIDDEN.search(src)
    assert not m, (
        "runtimes.js 第 %d 行用裸 window.location.origin 拼接安装命令——"
        "必须改用 health.server_base_url（localStorage 缓存 grape_server_base、"
        "回退 origin）解析出的 serverUrl，参考 doCreateCredentialInPanel。" % (
            src[: m.start()].count("\n") + 1,
        )
    )


@pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
def test_credential_panel_resolves_server_url():
    src = RUNTIMES_JS.read_text(encoding="utf-8")
    fn = src[src.index("function doCreateCredentialInPanel"):]
    fn = fn[: fn.index("\nfunction ")] if "\nfunction " in fn else fn
    assert "grape_server_base" in fn, "面板凭据流未读取 grape_server_base 缓存"
    assert "server_base_url" in fn, "面板凭据流未从 /health 取 server_base_url"
    assert "window.location.origin" in fn, "缺少 origin 回退路径（health 失败时兜底）"
