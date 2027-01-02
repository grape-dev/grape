"""`scripts/check-doc-redaction.py` 规则表的口径回归。

这条门禁挂在 `scripts/check-security-pr.sh` 的 `run_required` 上（PR 必过），也挂在
`scripts/check-all.sh` 的默认分支上——它误判一条，就是一次「改了正常代码却被要求脱敏，
或者干脆把 PR 卡死」。此前它一条用例都没有。

**为什么字面量要拼装**：这个文件自己也在脱敏门禁的扫描面里。断言里写全的敏感样例
（个人家目录、部署路径、内网 IP、飞书 chat_id、四位零填充资产编号、小数阈值）会被门禁
当成真泄漏判红——我第一版就是这么被自己的门禁挡下来的，10 处命中。所以样例一律用
`_s()` 拼、资产编号用 `_pad4()` 生成。这条矛盾本身记在 issue #188。
"""

import importlib.util
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "check-doc-redaction.py"

spec = importlib.util.spec_from_file_location("check_doc_redaction", _SCRIPT)
assert spec is not None and spec.loader is not None
redact = importlib.util.module_from_spec(spec)
sys.modules["check_doc_redaction"] = redact
spec.loader.exec_module(redact)

ASSET = "资产编号（应改为 master-N / worker-N）"
ABS_PATH = "服务器内部绝对路径"
RFC1918 = "内网 IP（RFC1918）"


def _s(*parts: str) -> str:
    """把断言用的样例拼出来，避免源码里留下完整明文。"""
    return "".join(parts)


def _pad4(n: int) -> str:
    """四位零填充的资产编号（源码里不留明文）。"""
    return f"{n:04d}"


def _hits(tmp_path, line, name="sample.py"):
    fp = tmp_path / name
    fp.write_text(line + "\n", encoding="utf-8")
    return redact.scan_files([str(fp)])


def _descs(tmp_path, line, name="sample.py"):
    return [h.split("[", 1)[1].split("]", 1)[0] for h in _hits(tmp_path, line, name)]


class TestAssetNumberRule:
    """资产编号规则只认四位零填充的十个号（下界到上界），不能吃掉小数与十六进制尾巴。"""

    def test_real_asset_code_is_flagged(self, tmp_path):
        assert ASSET in _descs(tmp_path, _s("节点 ", _pad4(1), " 磁盘快满"))

    def test_lower_and_upper_bound_are_flagged(self, tmp_path):
        for n in (1, 9, 10):
            assert ASSET in _descs(tmp_path, _s("扩容 ", _pad4(n), " 前先摘流量")), n

    def test_out_of_range_code_is_not_an_asset_number(self, tmp_path):
        for n in (0, 11, 100):
            assert _descs(tmp_path, _s("值 ", _pad4(n))) == [], n

    def test_float_literal_is_not_an_asset_number(self, tmp_path):
        """`te.StreamConfig(0.01, 0.0001, 1)` 曾被评为「资产编号」。"""
        assert _descs(tmp_path, _s("lambda: te.StreamConfig(0.01, 0.", _pad4(1), ", 1))")) == []

    def test_float_literal_with_leading_digit_is_not_an_asset_number(self, tmp_path):
        assert _descs(tmp_path, _s("retry_backoff = 1.", _pad4(10))) == []

    def test_hex_tail_of_event_id_is_not_an_asset_number(self, tmp_path):
        """WAF 事件 ID 尾巴里的那段十六进制曾被评为「资产编号」。"""
        line = _s('WAF_EVENT_ID = "03-clou-74-20261230094357-', _pad4(6), 'f4fa"')
        assert _descs(tmp_path, line) == []

    def test_go_zero_time_is_not_an_asset_number(self, tmp_path):
        """Go 的零值时间不是资产编号。"""
        assert _descs(tmp_path, _s('zero = "', _pad4(1), '-01-01T00:00:00Z"')) == []

    def test_identifier_containing_the_code_is_not_an_asset_number(self, tmp_path):
        assert _descs(tmp_path, _s("slot = v", _pad4(1))) == []


class TestHomeDirectoryRule:
    """`/home/<name>/` 只对「内部机器上某人的家目录」有意义，沙箱与 CI 的通用名不算。"""

    def test_sandbox_home_is_not_an_internal_path(self, tmp_path):
        """AgentSphere 沙箱里就是 `/home/user/repo`，业务代码必须能写它。"""
        assert _descs(tmp_path, _s('marker = Path("', "/home/", "user", '/repo/.git")')) == []

    def test_ci_runner_home_is_not_an_internal_path(self, tmp_path):
        assert _descs(tmp_path, _s("WORKDIR /home/", "runner", "/work/grape")) == []

    def test_named_person_home_is_still_an_internal_path(self, tmp_path):
        line = _s("cd /home/", "zhangsan", "/grape && ./run.sh")
        assert ABS_PATH in _descs(tmp_path, line)

    def test_deploy_path_is_still_an_internal_path(self, tmp_path):
        assert ABS_PATH in _descs(tmp_path, _s("cd /", "opt/grape", " && bash install-worker.sh"))

    def test_root_workspace_is_still_an_internal_path(self, tmp_path):
        assert ABS_PATH in _descs(tmp_path, _s("rm -rf /", "root/grape-workspaces/*"))


class TestOtherRulesStillFire:
    """收紧两条规则不得把其他规则一起打哑。"""

    def test_rfc1918_ip_is_flagged(self, tmp_path):
        ip = ".".join(["10", "2", "96", "11"])
        assert RFC1918 in _descs(tmp_path, _s("内网端点 http://", ip, ":8080/v1"))

    def test_lark_chat_id_is_flagged(self, tmp_path):
        assert "飞书群/会话 chat_id" in _descs(
            tmp_path, _s("chat_id = oc_", "0123456789ab", "cdef01"))

    def test_engine_credential_name_is_flagged(self, tmp_path):
        assert "引擎凭据名" in _descs(tmp_path, _s("cred = opencode-", "cred3"))

    def test_clean_line_has_no_hits(self, tmp_path):
        assert _hits(tmp_path, "for i in range(0, 10):\n    print(i)") == []


class TestSelfGuard:
    """规则表就住在这个文件里，它不能被自己判红。"""

    def test_rule_table_file_is_clean(self):
        assert redact.scan_files([str(_SCRIPT)]) == []

    def test_comment_exemption_is_scoped_to_the_rule_file(self, tmp_path):
        """别处的注释照样要判：豁免只给本文件。"""
        assert ABS_PATH in _descs(tmp_path, _s("# 老路径是 /", "opt/grape"), name="other.py")
