"""Issue #4427：hermes ACP 通道上下文环境变量谓词式放行 + 裁剪可观测。

回归背景：_build_acp_envs 此前用手写键名枚举，漏 REPO_OWNER / REPO_KEY /
ORG_ISSUE_NUMBER——服务端注入了、白名单裁掉了，沙箱任务里按技能约定
直接使用 $REPO_OWNER 的 runbook 全部失败。凭据键在 2026-11-22 已因同类
问题改为谓词转发，本组用例锁定上下文变量走同一形态：

  · REPO_*/GRAPE_* 前缀即透传（新增注入变量零改动）
  · 敏感后缀（*_TOKEN/_SECRET/_PASSWORD/_CREDENTIAL）拒绝表兜底
  · 「注入但被裁剪」的上下文键每任务 WARNING 一次（仅键名 + 任务标签）
  · 非前缀枚举键与 VCS 凭据谓词行为不变（本机 worker / opencode 路径回归）
"""
import logging

import pytest

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.agents.executor import (
    _build_acp_envs,
    _ACP_CONTEXT_ENV_KEYS,
    is_acp_context_env,
)
from src.domains.runtime.vcs.clone_endpoint import is_vcs_token_env


# ---------- 1) 谓词：前缀放行 ----------

@pytest.mark.parametrize("name", [
    "REPO_OWNER", "REPO_NAME", "REPO_FULL_NAME", "REPO_KEY",
    # ORG_ISSUE_NUMBER 非 REPO_/GRAPE_ 前缀，由 _ACP_CONTEXT_ENV_KEYS 枚举放行
    "GRAPE_ISSUE_ID", "GRAPE_SCENE_ID", "GRAPE_WORK_BRANCH",
    "GRAPE_SERVER_URL", "GRAPE_CLI_MODE", "GRAPE_LINKED_REPOS",
])
def test_context_env_prefix_recognised(name):
    assert is_acp_context_env(name)


# ---------- 2) 谓词：敏感后缀拒绝 ----------

@pytest.mark.parametrize("name", [
    "GRAPE_SESSION_TOKEN", "GRAPE_NEW_TOKEN", "REPO_DEPLOY_TOKEN",
    "GRAPE_SIGNING_SECRET", "REPO_REGISTRY_PASSWORD", "GRAPE_API_CREDENTIAL",
    "BOT_TOKEN", "USER_GITLAB_TOKEN", "", "ACCOUNT", "ISSUE_NUMBER",
    # QA 复审 S1/S2（PR #2289）：复数 `_TOKENS`/`_KEYS` 与 `_KEY` 家族必须被拒，
    # 否则 `GRAPE_LINKED_REPO_TOKENS`（关联仓 bot token 明文 JSON）、
    # `GRAPE_API_KEY`、`GRAPE_DB_ENCRYPTION_KEY`、`GRAPE_CREDENTIAL_KEYS`
    # 会被前缀放行进沙箱。
    "GRAPE_LINKED_REPO_TOKENS", "GRAPE_API_KEY", "GRAPE_DB_ENCRYPTION_KEY",
    "GRAPE_CREDENTIAL_KEYS", "REPO_DEPLOY_KEYS", "GRAPE_PROXY_TOKEN",
    # 架构守护复审 M1（2026-11-26）：敏感口径收敛同源 is_secret_name 后，权威表
    # 独有后缀 _SK/_PWD/_CREDENTIALS 也必须被拒（此前平行清单漏列）。
    "GRAPE_ACCESS_SK", "REPO_PROXY_PWD", "GRAPE_API_CREDENTIALS",
])
def test_sensitive_or_nonprefix_env_rejected(name):
    assert not is_acp_context_env(name)


def test_sensitive_suffixes_sourced_from_authoritative_is_secret_name():
    """M1 锁定（架构守护复审 2026-11-26）：拒绝口径必须同源于仓内权威判定
    scene_custom_env.is_secret_name——禁止在本文件重建平行后缀清单后各自漂移。
    断言 _is_sensitive_env_name 的行为与 is_secret_name 一致（权威表任意键），
    且 ACP 增量（_TOKENS/_KEYS）在权威判定之上叠加而非替换。"""
    import inspect
    from src.kernel.scene_custom_env import is_secret_name
    from src.domains.runtime.agents.executor import _is_sensitive_env_name
    src = inspect.getsource(_is_sensitive_env_name)
    assert "from src.kernel.scene_custom_env import is_secret_name" in src, \
        "敏感后缀判定必须引用权威 is_secret_name（单源），不得平行维护清单"
    assert "is_secret_name(name)" in src, "必须实际调用权威判定而非仅 import"
    # 行为一致性：权威表每个后缀的键，两口径同判
    for suffix in ("_KEY", "_SK", "_SECRET", "_TOKEN", "_PASSWORD", "_PWD", "_CREDENTIALS"):
        probe = "GRAPE_TEST" + suffix
        assert is_secret_name(probe) == _is_sensitive_env_name(probe) is True, probe
    # ACP 增量：复数后缀仍拒（权威表不覆盖但实测有明文撞名）
    for name in ("GRAPE_LINKED_REPO_TOKENS", "GRAPE_CREDENTIAL_KEYS"):
        assert _is_sensitive_env_name(name), name


def test_repo_key_explicitly_exempt_from_sensitive_suffix():
    """`REPO_KEY` 以 `_KEY` 结尾但不是凭据：验收 1 需要它在沙箱内可读。"""
    from src.domains.runtime.agents.executor import _ACP_CONTEXT_ENV_EXEMPT_KEYS
    assert "REPO_KEY" in _ACP_CONTEXT_ENV_EXEMPT_KEYS
    assert is_acp_context_env("REPO_KEY")
    env = _build_acp_envs({}, {"REPO_KEY": "gitcode:grape-dev/grape"})
    assert env["REPO_KEY"] == "gitcode:grape-dev/grape"


# ---------- 3) 透传：Issue #4427 验收第 1/2 条 ----------

def test_acp_env_forwards_repo_context_vars():
    """沙箱任务内 $REPO_OWNER/$REPO_NAME/$REPO_KEY 必须按注入值可读。"""
    proc_env = {
        "REPO_OWNER": "grape-dev",
        "REPO_NAME": "grape",
        "REPO_FULL_NAME": "grape-dev/grape",
        "REPO_KEY": "gitcode:grape-dev/grape",
    }
    env = _build_acp_envs({}, proc_env)
    assert env["REPO_OWNER"] == "grape-dev"
    assert env["REPO_NAME"] == "grape"
    assert env["REPO_FULL_NAME"] == "grape-dev/grape"
    assert env["REPO_KEY"] == "gitcode:grape-dev/grape"


def test_acp_env_forwards_issue_number_vars():
    """ORG_ISSUE_NUMBER / GRAPE_ISSUE_ID 有注入即有值。"""
    proc_env = {
        "ORG_ISSUE_NUMBER": "4427",
        "GRAPE_ISSUE_ID": "21205",
        "ISSUE_NUMBER": "4427",
        "ACCOUNT": "alice",
    }
    env = _build_acp_envs({}, proc_env)
    assert env["ORG_ISSUE_NUMBER"] == "4427"
    assert env["GRAPE_ISSUE_ID"] == "21205"
    assert env["ISSUE_NUMBER"] == "4427"
    assert env["ACCOUNT"] == "alice"
    # Issue #3905 源级守卫键不回退
    assert "GRAPE_ISSUE_ID" in _ACP_CONTEXT_ENV_KEYS


def test_acp_env_forwards_grape_session_token_via_enum():
    """GRAPE_SESSION_TOKEN 带敏感后缀，靠枚举放行，谓词拒绝不得误伤。"""
    env = _build_acp_envs({}, {"GRAPE_SESSION_TOKEN": "tk-x"})
    assert env["GRAPE_SESSION_TOKEN"] == "tk-x"


# ---------- 4) 拒绝：敏感后缀不进沙箱 ----------

def test_acp_env_rejects_sensitive_suffix_keys():
    proc_env = {
        "GRAPE_SIGNING_SECRET": "s",
        "REPO_DEPLOY_TOKEN": "t",
        "GRAPE_API_CREDENTIAL": "c",
        "OPENAI_API_KEY": "***",
        # QA 复审 S1（PR #2289）：`_KEY/_KEYS/_TOKENS` 家族实测曾被前缀放行
        "GRAPE_API_KEY": "k",
        "GRAPE_DB_ENCRYPTION_KEY": "ek",
        "GRAPE_CREDENTIAL_KEYS": "ck",
    }
    env = _build_acp_envs({}, proc_env)
    assert "GRAPE_SIGNING_SECRET" not in env
    assert "REPO_DEPLOY_TOKEN" not in env
    assert "GRAPE_API_CREDENTIAL" not in env
    assert "OPENAI_API_KEY" not in env
    assert "GRAPE_API_KEY" not in env
    assert "GRAPE_DB_ENCRYPTION_KEY" not in env
    assert "GRAPE_CREDENTIAL_KEYS" not in env


def test_acp_env_linked_repo_tokens_stays_trimmed():
    """`GRAPE_LINKED_REPO_TOKENS` 显式拒绝（QA 复审 Sp2，锁定既有裁剪行为）。

    该键是各关联仓 bot token 的明文 JSON（event_pipeline.py:5505 注入）。
    本 PR 只放行上下文变量，凭据面收敛（多仓 token 明文进 env 的 M8 议题）
    另案设计注入通道；沙箱侧未证明 repogit 依赖它，故保持裁剪、不随前缀扩展。
    """
    proc_env = {
        "REPO_OWNER": "grape-dev",
        "GRAPE_LINKED_REPOS": '[{"repo_key": "gitcode:o/r"}]',
        "GRAPE_LINKED_REPO_TOKENS": '{"gitcode:o/r": "bot-token-value"}',
    }
    env = _build_acp_envs({}, proc_env)
    assert env["REPO_OWNER"] == "grape-dev"
    assert env["GRAPE_LINKED_REPOS"] == '[{"repo_key": "gitcode:o/r"}]'
    assert "GRAPE_LINKED_REPO_TOKENS" not in env, "凭据映射键不得被前缀谓词放行"
    assert "bot-token-value" not in "".join(str(v) for v in env.values())


# ---------- 5) VCS 凭据谓词不受影响（回归） ----------

def test_acp_env_vcs_token_predicate_unchanged():
    proc_env = {
        "BOT_GITLAB_TOKEN": "gl", "USER_GITEE_TOKEN": "ge",
        "BOT_GITCODE_TOKEN": "gc", "BOT_TOKEN": "bt",
    }
    env = _build_acp_envs({}, proc_env)
    for k, v in proc_env.items():
        assert env[k] == v
    assert is_vcs_token_env("BOT_FUTURE_TOKEN")


# ---------- 6) 裁剪可观测：WARNING 有且仅一次，含键名与任务标识 ----------

def test_dropped_context_key_warns_once_with_name_and_label(caplog):
    proc_env = {
        "REPO_OWNER": "grape-dev",
        "GRAPE_NEW_SECRET": "injected-but-dropped",  # 前缀 + 敏感后缀 → 被裁
    }
    with caplog.at_level(logging.WARNING, logger="src.domains.runtime.agents.executor"):
        env = _build_acp_envs({}, proc_env, label="[task-4427] ")
    assert env["REPO_OWNER"] == "grape-dev"
    assert "GRAPE_NEW_SECRET" not in env
    warnings = [r for r in caplog.records
                if "dropped injected context keys" in r.getMessage()]
    assert len(warnings) == 1, "每任务 WARNING 有且仅有一次"
    msg = warnings[0].getMessage()
    assert "GRAPE_NEW_SECRET" in msg, "WARNING 必须含被裁键名"
    assert "[task-4427]" in msg, "WARNING 必须含任务标识"
    assert "injected-but-dropped" not in msg, "WARNING 不得打印变量值"


def test_no_warning_when_nothing_dropped(caplog):
    with caplog.at_level(logging.WARNING, logger="src.domains.runtime.agents.executor"):
        _build_acp_envs({}, {"REPO_OWNER": "grape-dev", "ACCOUNT": "a"}, label="[t] ")
    assert not [r for r in caplog.records
                if "dropped injected context keys" in r.getMessage()]


# ---------- 7) 本机 worker / opencode 路径回归（不改代码，仅锁行为） ----------

def test_enum_keys_still_forwarded_for_worker_and_opencode_paths():
    """非前缀枚举键放行逻辑不变（worker/opencode 路径同用该契约）。"""
    proc_env = {
        "GRAPE_SESSION_TOKEN": "tk", "ACCOUNT": "acct", "ISSUE_NUMBER": "42",
        "ORG_ISSUE_NUMBER": "42", "PR_NUMBER": "7", "DEVOPS_EVENT_TYPE": "a2a_event",
        "AGENT_NAME": "coding", "GIT_ASKPASS": "/tmp/ask", "NO_COLOR": "1",
    }
    env = _build_acp_envs({"_SANDBOX_BASE": "1"}, proc_env)
    assert env["_SANDBOX_BASE"] == "1"
    for k in ("GRAPE_SESSION_TOKEN", "ACCOUNT", "ISSUE_NUMBER", "ORG_ISSUE_NUMBER",
              "PR_NUMBER", "DEVOPS_EVENT_TYPE", "AGENT_NAME", "GIT_ASKPASS", "NO_COLOR"):
        assert k in env, f"枚举/plain 键 {k} 不得回退"


def test_source_guard_build_acp_envs_signature():
    """_run_cloud_sandbox 调用点已带任务标签（label）传递。"""
    import inspect
    src = inspect.getsource(ex)
    assert "_build_acp_envs(_sandbox_envs, proc_env, label)" in src
