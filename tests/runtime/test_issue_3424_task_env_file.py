"""Issue #3424：通用任务级 env 文件通道（GRAPE_TASK_ENV_FILE）。

背景：aishell-dsh 引擎的 bash 工具由 dsh 框架 `@deepseek-ai/dsh-subprocess` 的
`scrubbedParentEnv()` 拉起，父进程 env 中名字匹配 `/KEY|PASSWORD|SECRET|TOKEN/i`
的变量被删除 → 场景自定义变量（VOD_API_TOKEN）读空 → 技能整步跳过 → 流水线被
末节点自动结单。修法沿用既有 `GRAPE_AUTH_FILE` 手法，把该变量集合落成工位 cwd 下的
0600 文件，路径经 `GRAPE_TASK_ENV_FILE` 下发（不命中清洗正则）。

本文件覆盖验收第 2/3 条：
- 落工位 cwd、权限 0600、`.git/info/exclude` 含忽略模式、任务结束清理；
- `GRAPE_SESSION_TOKEN` 既有 `GRAPE_AUTH_FILE` 链路零回归；
- 读取合并顺序（文件优先、文件缺失 fallback env）。
"""
from __future__ import annotations

import os
import subprocess
import time

import pytest

from src.domains.runtime.engine import task_env_file as tef


# ── 敏感名判定：与 dsh 的 SENSITIVE_ENV_PATTERN 逐字一致 ────────────────────

@pytest.mark.parametrize("name", [
    "VOD_API_TOKEN",      # 本单实证变量
    "DB_PASSWORD",
    "APP_SECRET",
    "OPENAI_KEY",
    "any_token",          # 大小写不敏感
    "TOKEN",
])
def test_sensitive_name_matches_dsh_pattern(name):
    assert tef.is_sensitive_name(name) is True


@pytest.mark.parametrize("name", ["VOD_API_CRED", "REPO_OWNER", "", "GRAPE_TASK_ENV_FILE"])
def test_sensitive_name_non_matching(name):
    """判定只按 dsh 正则——不自行加词、不加边界（方向 C 改名规避不在本单范围）。"""
    assert tef.is_sensitive_name(name) is False


def test_sensitive_name_is_substring_match_like_dsh():
    """dsh 是 substring 匹配：含 KEY/TOKEN 即命中，不做词边界（KEYRING_PATH2 同样被洗）。"""
    assert tef.is_sensitive_name("KEYRING_PATH2") is True


# ── 下发侧分离 ────────────────────────────────────────────────────────────

def test_split_task_env_separates_and_keeps_session_token():
    """命中正则的键走文件通道；其余（含 GRAPE_SESSION_TOKEN 专属通道）留在 env。"""
    env_extra = {
        "VOD_API_TOKEN": "vod-token-value",
        "DB_PASSWORD": "p@ss word",
        "REPO_OWNER": "grape-dev",
        "ISSUE_NUMBER": "3424",
        "GRAPE_SESSION_TOKEN": "tk_keep_me",
    }
    plain, sensitive = tef.split_task_env(env_extra)
    assert sensitive == {"VOD_API_TOKEN": "vod-token-value", "DB_PASSWORD": "p@ss word"}
    assert plain == {"REPO_OWNER": "grape-dev", "ISSUE_NUMBER": "3424",
                     "GRAPE_SESSION_TOKEN": "tk_keep_me"}
    # 不修改入参（executor 可能复用同一 dict）
    assert env_extra["VOD_API_TOKEN"] == "vod-token-value"


def test_split_task_env_handles_none_and_empty():
    assert tef.split_task_env(None) == ({}, {})
    assert tef.split_task_env({}) == ({}, {})


def test_split_task_env_coerces_non_str_values():
    """env_extra 里的非字符串值（int/bool）要能落文件，不得 TypeError。"""
    _, sensitive = tef.split_task_env({"RETRY_TOKEN": 3, "FLAG_SECRET": None})
    assert sensitive == {"RETRY_TOKEN": "3", "FLAG_SECRET": ""}


# ── 文件生成：位置 / 权限 / 内容 ──────────────────────────────────────────

def test_write_task_env_file_in_cwd_0600(tmp_path):
    path = tef.write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "vod-token-value"})
    assert path
    assert os.path.dirname(path) == str(tmp_path)          # 落工位 cwd（不落 /tmp）
    assert os.path.basename(path).startswith(".grape-task-")
    assert os.path.basename(path).endswith(".env")
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"  # 0600
    assert tef.parse_env_lines(open(path, encoding="utf-8").read()) == {
        "VOD_API_TOKEN": "vod-token-value"}


def test_write_task_env_file_fallback_dir_keeps_prefix_for_cleanup(tmp_path):
    """CS4-21：cwd 不可用回退 tempfile 时，文件名必须保持 ENV_FILE_PREFIX——
    清理侧（executor 显式删的 basename 前缀判定 + 陈旧 glob）只认该前缀，
    前缀分叉会让 /tmp 凭据文件永久残留。"""
    path = tef.write_task_env_file(None, {"VOD_API_TOKEN": "***"})
    assert path
    assert os.path.basename(path).startswith(tef.ENV_FILE_PREFIX)
    # 收尾显式删除链路（_cleanup_session_auth_file 的本任务判定）能识别该文件
    from src.domains.runtime.agents.executor import _cleanup_session_auth_file
    _cleanup_session_auth_file(None, None, None, path)
    assert not os.path.exists(path)


def test_render_env_lines_is_shell_sourceable(tmp_path):
    """值是 POSIX 可 source 的引号形式：技能 `source "$GRAPE_TASK_ENV_FILE"` 直接可用。"""
    items = {"VOD_API_TOKEN": "vod-token-value", "DB_PASSWORD": "p@ss 'w ord'", "MULTI_SECRET": "a\nb"}
    path = tef.write_task_env_file(str(tmp_path), items)
    assert path
    script = '. "%s"; printf "%%s|%%s|%%s" "$VOD_API_TOKEN" "$DB_PASSWORD" "$MULTI_SECRET"' % path
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "vod-token-value|p@ss 'w ord'|a\nb"


def test_write_task_env_file_skips_non_posix_names(tmp_path):
    """非法变量名不入文件（会让相邻合法行一起失效），但合法键照常写入。"""
    path = tef.write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "v", "1BAD-NAME": "x"})
    assert path
    parsed = tef.parse_env_lines(open(path, encoding="utf-8").read())
    assert parsed == {"VOD_API_TOKEN": "v"}


def test_write_task_env_file_returns_none_without_items(tmp_path):
    assert tef.write_task_env_file(str(tmp_path), {}) is None


def test_parse_env_lines_roundtrip_and_tolerates_garbage():
    items = {"VOD_API_TOKEN": "a b", "DB_PASSWORD": "", "APP_SECRET": "x'y"}
    text = tef.render_env_lines(items) + "not a kv line\n# comment\nBAD-NAME='x'\n"
    assert tef.parse_env_lines(text) == items


# ── git 忽略：.git/info/exclude 含通配模式 ────────────────────────────────

def test_write_task_env_file_registers_git_exclude(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=30)
    path = tef.write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "v"})
    assert path
    excl = tmp_path / ".git" / "info" / "exclude"
    assert excl.is_file()
    assert tef.ENV_FILE_GLOB in excl.read_text(encoding="utf-8").splitlines()

    # 幂等：再次写文件不重复追加
    tef.write_task_env_file(str(tmp_path), {"APP_SECRET": "v2"})
    lines = excl.read_text(encoding="utf-8").splitlines()
    assert lines.count(tef.ENV_FILE_GLOB) == 1

    # 未被 git status 视为未跟踪（不污染任务分支收尾的 git add -A）
    status = subprocess.run(["git", "-C", str(tmp_path), "status", "--porcelain"],
                            capture_output=True, text=True, timeout=30).stdout
    assert ".grape-task-" not in status


def test_register_git_exclude_no_git_repo_is_non_blocking(tmp_path):
    """非 git 工位（纯目录任务）不得抛异常——通道失败不阻断执行。"""
    assert tef.register_git_exclude(str(tmp_path), [tef.ENV_FILE_GLOB]) is False


# ── 合并顺序：文件优先、文件缺失 fallback env ────────────────────────────

def test_apply_task_env_channel_sets_entrypoints(tmp_path):
    env = {}
    path = tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "vod-token-x"})
    assert path and env[tef.ENV_FILE_VAR] == path
    # 变量名不命中 dsh 清洗正则 → 子进程侧可继续读到路径
    assert tef.is_sensitive_name(tef.ENV_FILE_VAR) is False
    # BASH_ENV 让 bash 非交互启动时自动 source（技能无需改动即可读值）
    assert env["BASH_ENV"] == path
    assert tef.parse_env_lines(open(path, encoding="utf-8").read())["VOD_API_TOKEN"] == "vod-token-x"


def test_apply_task_env_channel_respects_existing_bash_env(tmp_path):
    """既有 BASH_ENV 不被覆盖（不改变引擎/用户配置）；读取入口仍照常下发。"""
    env = {"BASH_ENV": "/opt/user/startup.sh"}
    tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "v"})
    assert env["BASH_ENV"] == "/opt/user/startup.sh"
    assert env[tef.ENV_FILE_VAR]


def test_apply_task_env_channel_falls_back_to_env_on_write_failure(tmp_path, monkeypatch):
    """写文件失败不阻断：值退回 env（既有 fallback 语义），不抛异常。"""
    monkeypatch.setattr(tef, "write_task_env_file", lambda *a, **kw: None)
    env = {}
    assert tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "v"}) is None
    assert env["VOD_API_TOKEN"] == "v"          # 退回 env
    assert tef.ENV_FILE_VAR not in env


# ── 清理：收口在 executor._cleanup_session_auth_file（显式删 + 陈旧阈值兜底）──
# 原模块级 cleanup_task_env_files(cwd) 的无条件通配删除已删：统一入口下它会误删
# 同 cwd 并发任务的活跃文件（QA 架构守护 Medium / openspec CS1-17 双轨点名）。

def _executor_cleanup(cwd, auth_file=None, started_at=None, task_env_file=None):
    from src.domains.runtime.agents.executor import _cleanup_session_auth_file
    _cleanup_session_auth_file(str(cwd), auth_file, started_at, task_env_file)


def test_cleanup_removes_this_task_env_file(tmp_path):
    """本任务文件按显式路径删——不等 6h 陈旧闸。"""
    path = tef.write_task_env_file(str(tmp_path), {"VOD_API_TOKEN": "***"})
    assert path and os.path.isfile(path)
    _executor_cleanup(tmp_path, task_env_file=path)
    assert not os.path.exists(path)


def test_cleanup_keeps_active_concurrent_task_files(tmp_path):
    """同 cwd 另一活跃任务（mtime 新）的文件不能被本任务收尾误删。"""
    other = tef.write_task_env_file(str(tmp_path), {"APP_SECRET": "***"})
    assert other
    _executor_cleanup(tmp_path)                   # 本任务无文件 → 只走陈旧闸
    assert os.path.exists(other)


def test_cleanup_sweeps_stale_task_files(tmp_path):
    """崩溃残留（mtime 早于 6h 阈值）被兜底清扫；非专属命名空间的文件不动。"""
    stale = tef.write_task_env_file(str(tmp_path), {"APP_SECRET": "***"})
    assert stale
    keep = tmp_path / "keep.txt"
    keep.write_text("x", encoding="utf-8")
    old = time.time() - 7 * 60 * 60
    os.utime(stale, (old, old))
    _executor_cleanup(tmp_path)
    assert not os.path.exists(stale)
    assert keep.exists()


# ── _call_prepare_env 的签名内省：新形参不得让旧后端整条钩子失效 ──────────

def test_call_prepare_env_does_not_pass_task_env_to_old_signature():
    """codearts/mock 这类 `prepare_env(env, cwd)` 的老签名：不得收到 `task_env`。"""
    from src.domains.runtime.agents.executor import _call_prepare_env

    seen = {}

    def old_prepare_env(env, cwd=""):
        seen["cwd"] = cwd
        return "auth-file"

    assert _call_prepare_env(old_prepare_env, {}, "/w", {"VOD_API_TOKEN": "***"}) == "auth-file"
    assert seen == {"cwd": "/w"}


def test_call_prepare_env_passes_task_env_when_accepted():
    """实现方显式接收 `task_env` 时才传——通道因此可达。"""
    from src.domains.runtime.agents.executor import _call_prepare_env

    def new_prepare_env(env, cwd="", task_env=None):
        return dict(task_env or {})

    assert _call_prepare_env(new_prepare_env, {}, "/w", {"VOD_API_TOKEN": "***"}) == \
        {"VOD_API_TOKEN": "***"}


# ── 引擎适配侧：prepare_env 生成文件且不改既有 GRAPE_AUTH_FILE 语义 ──────

def test_prepare_env_writes_task_env_file(tmp_path):
    from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend

    backend = AishellDshACPBackend()
    env = {}
    backend.prepare_env(env, cwd=str(tmp_path),
                        task_env={"VOD_API_TOKEN": "vod-token-value"})
    path = env.get(tef.ENV_FILE_VAR)
    assert path and os.path.dirname(path) == str(tmp_path)
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert tef.parse_env_lines(open(path, encoding="utf-8").read()) == {
        "VOD_API_TOKEN": "vod-token-value"}


def test_prepare_env_session_token_chain_unchanged(tmp_path):
    """零回归：GRAPE_SESSION_TOKEN 仍走 GRAPE_AUTH_FILE，两者并存互不影响。"""
    from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend

    backend = AishellDshACPBackend()
    env = {"GRAPE_SESSION_TOKEN": "tk_regression"}
    auth_path = backend.prepare_env(env, cwd=str(tmp_path),
                                    task_env={"VOD_API_TOKEN": "vod-token-1"})
    assert auth_path == env["GRAPE_AUTH_FILE"]
    assert os.path.basename(auth_path).startswith(".grape-sess-")
    with open(auth_path, encoding="utf-8") as fh:
        assert fh.read() == "tk_regression"
    # 会话 token 不进通用文件（否则既有 GRAPE_AUTH_FILE 链路读空）
    assert "GRAPE_SESSION_TOKEN" not in tef.parse_env_lines(
        open(env[tef.ENV_FILE_VAR], encoding="utf-8").read())


def test_prepare_env_without_task_env_is_noop(tmp_path):
    from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend

    env = {}
    assert AishellDshACPBackend().prepare_env(env, cwd=str(tmp_path)) is None
    assert tef.ENV_FILE_VAR not in env


def test_prepare_env_task_env_failure_is_non_blocking(tmp_path, monkeypatch):
    """通道写失败：不抛异常，值退回 env（dsh 仍会洗，但不改变既有降级语义）。"""
    from src.domains.runtime.agents import aishell_acp

    monkeypatch.setattr(tef, "write_task_env_file", lambda *a, **kw: None)
    env = {}
    aishell_acp.AishellDshACPBackend().prepare_env(
        env, cwd=str(tmp_path), task_env={"VOD_API_TOKEN": "v"})
    assert env["VOD_API_TOKEN"] == "v"


# ── 下发侧接线：executor 剔除 → 文件 → 任务结束清理 ──────────────────────

class _FakeAishellBackend:
    """替身：记录 prepare_env 收到的 task_env、最终 Popen env、任务期文件内容。

    状态挂在实例上（不是类级 dict）：类级共享会让用例互相污染——随机顺序/并行
    （xdist）重排时前一条用例的记录会漏进后一条（审查 CS7-06）。
    """

    name = "aishell-dsh"
    # 与真实 backend 一致：executor._stream_acp 靠该钩子判定是否分离任务级敏感 env，
    # 靠 acp_backend() 分派到统一 ACP 入口（P0a A3 之后不再有 _stream_aishell_dsh_acp）。
    task_env_file_channel = True

    def __init__(self):
        self.captured_env: dict = {}
        self.prepared_task_env: dict = {}
        self.file_content_in_run: dict = {}

    def acp_backend(self):
        return self

    def get_env(self, account="", user_id=0):
        return {"PATH": "/usr/bin"}

    def prepare_env(self, env, cwd="", task_env=None):
        from src.domains.runtime.engine.task_env_file import apply_task_env_channel

        self.prepared_task_env = dict(task_env or {})
        return apply_task_env_channel(env, cwd, task_env or {})

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        from src.domains.runtime.engine.task_env_file import parse_env_lines

        self.captured_env = dict(env or {})
        # 任务执行期（finally 清理之前）读文件：技能/CLI 读取侧看到的就是这份内容
        _path = self.captured_env.get("GRAPE_TASK_ENV_FILE") or ""
        if _path and os.path.isfile(_path):
            with open(_path, encoding="utf-8") as fh:
                self.file_content_in_run = parse_env_lines(fh.read())
        yield ("done", {"exit_code": 0, "text": "", "oc_session_id": "",
                        "errors": [], "stderr": ""})


def _run_aishell_stream(monkeypatch, tmp_path, env_extra):
    """驱动统一 ACP 入口，返回 (events, 替身实例)——断言都读实例上的记录。"""
    from src.domains.runtime.agents import executor as ex

    monkeypatch.setattr("src.domains.runtime.agents.aishell_acp.AishellDshACPBackend",
                        _FakeAishellBackend)
    backend = _FakeAishellBackend()
    events = list(ex._stream_acp(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend=backend, account="u", user_id=0, env_extra=env_extra,
        bot_token="", user_token="", agent_name="", agent_label="",
        max_exec_seconds=60, repo_key="",
    ))
    return events, backend


def test_executor_moves_sensitive_env_extra_to_file(monkeypatch, tmp_path):
    """VOD_API_TOKEN 不进子进程 env，改由 GRAPE_TASK_ENV_FILE 指向的文件承载。"""
    _, backend = _run_aishell_stream(monkeypatch, tmp_path, {
        "VOD_API_TOKEN": "vod-token-value",
        "REPO_OWNER": "grape-dev",
    })
    env = backend.captured_env
    assert "VOD_API_TOKEN" not in env                       # 已剔除
    assert env["REPO_OWNER"] == "grape-dev"                 # 非敏感键原样下发
    assert backend.prepared_task_env == {"VOD_API_TOKEN": "vod-token-value"}
    assert env[tef.ENV_FILE_VAR].startswith(str(tmp_path))
    # 任务执行期文件内容 = 剔除掉的那份键值（读取侧据此合并）
    assert backend.file_content_in_run == {"VOD_API_TOKEN": "vod-token-value"}


def test_executor_keeps_session_token_in_env(monkeypatch, tmp_path):
    """零回归：GRAPE_SESSION_TOKEN 仍留在 env（供既有 GRAPE_AUTH_FILE 通道落盘）。"""
    _, backend = _run_aishell_stream(monkeypatch, tmp_path,
                                     {"GRAPE_SESSION_TOKEN": "tk_x", "VOD_API_TOKEN": "vod-token-1"})
    assert backend.captured_env["GRAPE_SESSION_TOKEN"] == "tk_x"
    assert backend.prepared_task_env == {"VOD_API_TOKEN": "vod-token-1"}


def test_executor_cleans_task_env_file_after_run(monkeypatch, tmp_path):
    """任务结束（含异常/超时）后工位内不留任务级 env 文件。"""
    _run_aishell_stream(monkeypatch, tmp_path, {"VOD_API_TOKEN": "vod-token-1"})
    leftovers = [p for p in os.listdir(tmp_path) if p.startswith(".grape-task-")]
    assert leftovers == []


def test_executor_does_not_split_without_prepare_env(monkeypatch, tmp_path):
    """自报通道但无 prepare_env 的后端不分离：否则值既不进 env 也不落文件（静默丢失）。

    看护 executor 里的复合守卫（task_env_file_channel AND callable(prepare_env)）；
    去掉 prepare_env 判据即翻红。
    """
    from src.domains.runtime.agents import executor as ex

    class _NoPrepareEnv:
        name = "aishell-dsh"
        task_env_file_channel = True

        def __init__(self):
            self.captured_env: dict = {}

        def acp_backend(self):
            return self

        def get_env(self, account="", user_id=0):
            return {"PATH": "/usr/bin"}

        def stream_execute(self, prompt, cwd, session_id="", env=None,
                           max_exec_seconds=600, agent_label=""):
            self.captured_env = dict(env or {})
            yield ("done", {"exit_code": 0, "text": "", "oc_session_id": "",
                            "errors": [], "stderr": ""})

    backend = _NoPrepareEnv()
    list(ex._stream_acp(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend=backend, account="u", user_id=0, env_extra={"VOD_API_TOKEN": "v"},
        bot_token="", user_token="", agent_name="", agent_label="",
        max_exec_seconds=60, repo_key="",
    ))
    assert backend.captured_env["VOD_API_TOKEN"] == "v"     # 原样进 env，不静默丢

# ── 机制级验证：模拟 dsh 的 scrubbedParentEnv() 后仍可取值（验收第 1 条机制）──

def _dsh_scrubbed_parent_env(env: dict) -> dict:
    """复刻 dsh 的 `scrubbedParentEnv()`：删名字命中敏感模式的键 + 所有 `DSH_*`。

    判据不在此处另写正则：统一消费 ``task_env_file.is_sensitive_name``（生产侧对
    dsh scrub 正则的唯一镜像），避免「测试自己一份、线上另一份」两处漂移。
    刻意不做"平台侧放宽"——模拟的就是清洗方的行为，用来证明文件通道是唯一
    能让技能 bash 读到这些值的路径。
    """
    return {k: v for k, v in env.items()
            if not tef.is_sensitive_name(k) and not k.upper().startswith("DSH_")}


def test_scrubbed_parent_env_loses_token_without_file_channel():
    """反证：不做文件通道时，dsh 清洗后 VOD_API_TOKEN 就是"不存在"（本单根因）。"""
    scrubbed = _dsh_scrubbed_parent_env({"VOD_API_TOKEN": "vod-token-x", "REPO_OWNER": "grape-dev"})
    assert "VOD_API_TOKEN" not in scrubbed
    assert scrubbed["REPO_OWNER"] == "grape-dev"


def test_skill_bash_reads_value_after_dsh_scrub(tmp_path):
    """机制闭环：dsh 清洗父环境后，技能 bash 经 BASH_ENV 仍能读到 VOD_API_TOKEN。"""
    env = {}
    tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "vod-token-value"})
    assert tef.is_sensitive_name("BASH_ENV") is False
    assert tef.is_sensitive_name(tef.ENV_FILE_VAR) is False

    scrubbed = _dsh_scrubbed_parent_env(dict(env, VOD_API_TOKEN="would-be-scrubbed"))
    assert "VOD_API_TOKEN" not in scrubbed                # dsh 仍然洗掉了 env 里的值
    assert scrubbed[tef.ENV_FILE_VAR] == env[tef.ENV_FILE_VAR]   # 但路径变量存活
    assert scrubbed["BASH_ENV"] == env["BASH_ENV"]

    # 技能 bash：模拟 dsh 用 scrubbed env spawn `bash -c '...'`
    script = 'printf "%s" "${VOD_API_TOKEN:-MISSING}"'
    out = subprocess.run(["bash", "-c", script], env=dict(scrubbed, PATH="/usr/bin:/bin"),
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "vod-token-value"


def test_skill_bash_explicit_source_when_bash_env_ignored(tmp_path):
    """跨 shell 兜底：不依赖 BASH_ENV 的显式 source 同样能合并（技能读取约定）。"""
    env = {}
    tef.apply_task_env_channel(env, str(tmp_path), {"VOD_API_TOKEN": "vod-token-2"})
    scrubbed = _dsh_scrubbed_parent_env(env)
    scrubbed.pop("BASH_ENV", None)                        # 假设 sh/bash 不认 BASH_ENV
    script = '. "$GRAPE_TASK_ENV_FILE"; printf "%s" "${VOD_API_TOKEN:-MISSING}"'
    out = subprocess.run(["bash", "-c", script], env=dict(scrubbed, PATH="/usr/bin:/bin"),
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "vod-token-2"


def test_multiline_value_roundtrip_between_render_and_parse():
    """复审 CS1-14：含换行/引号的值 render→parse 必须逐字节还原（两侧协议对称）。

    真实形态：场景自定义值常带多行 PEM / 含引号的口令。render 用 ``shlex.quote``
    写成跨行单引号串，读侧若逐行 ``splitlines`` 会「No closing quotation」整键丢弃，
    shell ``source`` 却读得对——即「技能读到、Python 读侧空值」的分叉。
    """
    from src.domains.runtime.engine import task_env_file as tef
    items = {
        "PEM_KEY": "-----BEGIN KEY-----\nline-a\nline-b\n-----END KEY-----",
        "QUOTED": "it's \"quoted\" and\nspans lines",
        "PLAIN": "single",
    }
    text = tef.render_env_lines(items)
    assert tef.parse_env_lines(text) == items
    # shell 侧同一份文件也读得出（比对 bash source 后的值）
    import os
    import subprocess
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8") as fh:
        fh.write(text)
        path = fh.name
    try:
        out = subprocess.run(
            ["bash", "-c", '. "$1"; printf "%s" "${PEM_KEY}"', "bash", path],
            capture_output=True, text=True, timeout=10,
            env=dict(os.environ, PATH="/usr/bin:/bin"))
    finally:
        os.unlink(path)
    assert out.returncode == 0, out.stderr
    assert out.stdout == items["PEM_KEY"]


def test_parse_env_lines_drops_truncated_multiline_block():
    """复审 CS1-14：文件截断在引号内 → 丢该键、不抛、不影响其它键。"""
    from src.domains.runtime.engine import task_env_file as tef
    text = "export OK='1'\nexport BAD='unclosed\nstill-open\n"
    parsed = tef.parse_env_lines(text)
    assert parsed.get("OK") == "1"
    assert "BAD" not in parsed


def test_suite_is_registered_in_ci_workflow():
    """架构守护 F1（规则外门禁事实）：本套件必须登记进 CI 白名单。

    `.github/workflows/lint.yml` 是**逐文件** pytest 清单，没有目录级兜底——
    新增套件不登记 = CI 零命中，本文件的凭据文件护栏退化后不会变红，
    PR 声明的用例数也无法在 PR 上复算。这条断言把「记得加 step」变成硬检查。
    """
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    assert "tests/runtime/test_issue_3424_task_env_file.py" in wf, (
        "本套件未登记进 .github/workflows/lint.yml（CI 逐文件白名单，无目录级兜底）")


def test_split_task_env_non_posix_sensitive_key_stays_in_env():
    """CS6-02：非 POSIX 名（含 `-`）的敏感键留在 env——进文件通道会被 render
    skip（无法 source），值从 env 分离又不落文件 = 静默丢失。"""
    env_extra = {"VOD-API-TOKEN": "dash-key-secret", "VOD_API_TOKEN": "ok-token"}
    plain, sensitive = tef.split_task_env(env_extra)
    assert sensitive == {"VOD_API_TOKEN": "ok-token"}
    assert plain["VOD-API-TOKEN"] == "dash-key-secret"   # 显式留在 env，不静默丢
