import os
import re
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_ROOT = REPO_ROOT / "src"

_PLATFORM_TOKEN = re.compile(r'''["'](gitcode|github|gitee|gitlab)["']''')

_COMPARE_PATTERN = re.compile(
    r'''\bprovider\s*(?:==|!=)\s*["'](gitcode|github|gitee|gitlab)["']'''
    r'''|["'](gitcode|github|gitee|gitlab)["']\s*(?:==|!=)\s*\bprovider''')


_PREFIX = {
    "vcs/": "domains/runtime/vcs/", "user/": "domains/mgmt/user/", "im/": "domains/runtime/im/",
    "runtime/": "domains/runtime/engine/", "agent/": "domains/runtime/agents/",
    "admin/": "domains/mgmt/admin/", "storage/": "domains/runtime/storage/",
    "observability/": "domains/insight/observability/",
}
_TOPMAP = {"repo.py": "kernel/repo.py", "repo_key.py": "kernel/repo_key.py",
           "repo_migrate.py": "kernel/repo_migrate.py", "token_resolver.py": "kernel/token_resolver.py",
           "token_service.py": "kernel/token_service.py", "session_manager.py": "kernel/session_manager.py",
           "prompt_builder.py": "kernel/prompt_builder.py", "config.py": "kernel/config.py",
           "mysql_compat.py": "kernel/mysql_compat.py", "worker_package.py": "kernel/worker_package.py",
           "outbound_ledger.py": "kernel/outbound_ledger.py", "api/event_pipeline.py": "domains/runtime/pipeline/event_pipeline.py"}
_ROUTE_DOM = {"agents": "mgmt", "auth": "mgmt", "autopilot": "mgmt", "community": "mgmt", "devstage": "mgmt",
              "feedback": "mgmt", "feishu_card": "mgmt", "feishu_onboard": "mgmt", "grape_auth": "mgmt",
              "knowledge": "mgmt", "orgs": "mgmt", "patrol": "mgmt", "repos": "mgmt", "scenes": "mgmt",
              "settings": "mgmt", "skills": "mgmt", "templates": "mgmt",
              "chat": "runtime", "events": "runtime", "issues": "runtime", "pipeline": "runtime",
              "runtime": "runtime", "runtime_view": "runtime", "task_logs": "runtime", "tasks": "runtime",
              "webhook": "runtime", "dashboard": "insight", "health": "insight", "latency": "insight",
              "observability": "insight", "search": "insight"}


def _norm_path(rel: str) -> str:
    if rel in _TOPMAP:
        return _TOPMAP[rel]
    if rel.startswith("api/routes/"):
        name = rel[len("api/routes/"):-3]
        if name in _ROUTE_DOM:
            return f"domains/{_ROUTE_DOM[name]}/routes/{name}.py"
    for old, new in _PREFIX.items():
        if rel.startswith(old) and not rel.startswith("domains/"):
            return new + rel[len(old):]
    return rel

_COMPARE_BASELINE_RAW = {
    ('domains/mgmt/user/db.py', 'if provider != "github":'): 1,
    ('api/routes/issues.py', 'if provider == "github":'): 0,
    ('domains/mgmt/plugin_market/source_consistency.py', 'if provider == "gitcode":'): 1,
    ('domains/mgmt/user/task_token_identity.py', 'if provider == "gitcode":'): 1,
    ('domains/mgmt/user/task_token_identity.py', 'if provider == "github":'): 1,
    ('domains/runtime/engine/branch_guard.py', 'if provider != "github" or not files:'): 1,
    ('domains/runtime/engine/branch_guard.py', 'if provider != "github":'): 1,
    ('domains/runtime/issues_center.py', 'if provider == "github":'): 2,
    ('domains/runtime/issues_center.py', 'if provider == "gitlab":'): 1,
    ('domains/runtime/vcs/token_error.py', '文案层唯一入口——调用点禁止写 `provider == "github"` 这类按平台名分文案，'): 1,
    ('domains/runtime/vcs/token_error.py', '调用点不再写 `if provider == "github"`。'): 1,
}

BASELINE_RAW = {
    ('repo.py', '_HOSTS = {"gitcode": "gitcode.com", "github": "github.com"}'): 1,
    ('repo.py', '_API_BASES = {"gitcode": "https://gitcode.com/api/v5", "github": "https://api.github.com"}'): 1,
    ('domains/runtime/engine/repogit.py', '_HOSTS = {"gitcode": "gitcode.com", "github": "github.com"}'): 1,
    ('repo_key.py', '_UM_PROVIDER_COLUMNS = {"gitcode": "gitcode_user", "github": "github_login"}'): 1,
    ('repo_key.py', '_DIALECT_FALLBACK = {"github": "github", "gitlab": "gitlab"}'): 1,
    ('domains/mgmt/user/db.py', 'provider: "gitcode" 查 GitCode 路径 B 仓库，"github" 查 GitHub 路径 B 仓库。'): 1,
    ('domains/mgmt/user/db.py', 'provider: "gitcode" 或 "github"'): 1,
    ('api/oauth_token.py', 'provider: "gitcode" 或 "github"'): 1,
    ('domains/runtime/engine/bot_token_health.py', 'provider: "gitcode" 或 "github"'): 1,
    ('domains/runtime/engine/service.py', '_expired_provider = _provider.provider_name  # "gitcode" / "github"'): 1,
    ('api/event_pipeline.py', 'D29/S49：评论投递族原先的 "github"/"gitcode" 字面量统一收敛到此。'): 1,
    ('domains/runtime/vcs/dialects.py', '_DIALECTS = {"github": GitHubDialect, "gitlab": GitLabDialect}'): 1,
    ('domains/runtime/vcs/platform_card.py', '_VALID_DIALECTS = ("github", "gitlab")'): 1,
    ('api/routes/issues.py', 'result = {"gitcode": "skipped", "github": "skipped", "message": ""}'): 1,
    ('api/routes/issues.py', '"issue_closed": {"gitcode": "skipped", "github": "skipped"}}'): 2,
    ('domains/mgmt/user/credential_registry.py', 'return tuple(sorted(set(list_vcs_platforms()) | {"gitcode", "github"}))'): 1,
    ('api/routes/settings.py', '_LEGACY_PAT_FIELD_PROVIDERS = {"gitcode", "github"}'): 1,
    ('api/routes/webhook.py', 'if get_platform_card(provider) is None or provider in ("gitcode", "github"):'): 1,
    ('api/event_pipeline.py', '_ledger_record_comment("github" if _is_github_repo(repo_key) else "gitcode",'): 0,
    ('api/routes/issues.py', '_provider_name = "github" if is_github else "gitcode"'): 0,
    ('api/oauth_token.py', '"gitee": "Gitee", "gitlab": "GitLab"}'): 1,
    ('api/oauth_token.py', '_PROVIDER_LABELS = {"github": "GitHub", "gitcode": "GitCode",'): 1,
    ('domains/mgmt/plugin_market/source_consistency.py', 'if provider not in ("gitcode", "github"):'): 1,
    ('domains/mgmt/routes/skills.py', 'REPO_PARAM_PROVIDER_PREFIXES = ("gitcode", "github")'): 1,
    ('domains/mgmt/user/repo_manager.py', 'for _p in ("gitcode", "github"):'): 1,
    ('domains/mgmt/user/repo_manager.py', 'if _prov not in ("gitcode", "github"):'): 1,
    ('domains/mgmt/vcs/base.py', '"""provider 标识: "gitcode" / "github"。"""'): 1,
    ('domains/mgmt/vcs/factory.py', '"github": GitHubProvider, "gitlab": GitLabProvider}'): 1,
    ('domains/mgmt/vcs/factory.py', 'return {"gitcode": GitCodeProvider, "gitee": GiteeProvider,'): 1,
    ('domains/runtime/engine/env_extra_security.py', 'OAUTH_IDENTITY_PROVIDERS = ("gitcode", "github")  # 公开（跨模块复用；#2423 移植）'): 1,
    ('domains/runtime/engine/repogit.py', 'providers = ("gitcode", "github")'): 1,
}


BASELINE = {(_norm_path(k[0]), k[1]): v for k, v in BASELINE_RAW.items()}
_COMPARE_BASELINE = {(_norm_path(k[0]), k[1]): v for k, v in _COMPARE_BASELINE_RAW.items()}


def _scan_binary_enums() -> Counter:
    counts: Counter = Counter()
    for dirpath, _dirnames, filenames in os.walk(SRC_ROOT):
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            p = Path(dirpath) / fn
            for raw in p.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if len(set(_PLATFORM_TOKEN.findall(line))) == 2:
                    counts[(_norm_path(str(p.relative_to(SRC_ROOT))), line)] += 1
    return counts


def test_no_new_binary_platform_enumerations():
    current = _scan_binary_enums()
    regressions = []
    for key, n in current.items():
        allowed = BASELINE.get(key, 0)
        if n > allowed:
            regressions.append(f"{key[0]}: x{n} (基线豁免 {allowed}): {key[1][:100]}")
    assert not regressions, (
        "发现新增二元平台字面枚举（应改为 platform card 派生判定）：\n"
        + "\n".join(regressions)
    )


def test_baseline_points_still_exist():
    current = _scan_binary_enums()
    stale = [key for key in BASELINE if current.get(key, 0) < BASELINE[key]]
    assert not stale, f"基线点已消失，请从 BASELINE 摘除：{stale}"


def _scan_single_platform_compares() -> Counter:
    counts: Counter = Counter()
    for dirpath, _dirnames, filenames in os.walk(SRC_ROOT):
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            p = Path(dirpath) / fn
            for raw in p.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if _COMPARE_PATTERN.search(line):
                    counts[(_norm_path(str(p.relative_to(SRC_ROOT))), line)] += 1
    return counts


def test_no_new_single_platform_provider_compares():
    current = _scan_single_platform_compares()
    regressions = []
    for key, n in current.items():
        allowed = _COMPARE_BASELINE.get(key, 0)
        if n > allowed:
            regressions.append(f"{key[0]}: x{n} (基线豁免 {allowed}): {key[1][:100]}")
    assert not regressions, (
        "发现新增 provider 单平台字面量比较（应改为 platform card 派生判定）：\n"
        + "\n".join(regressions)
    )


def test_compare_baseline_points_still_exist():
    current = _scan_single_platform_compares()
    stale = [key for key in _COMPARE_BASELINE if current.get(key, 0) < _COMPARE_BASELINE[key]]
    assert not stale, f"基线点已消失，请从 _COMPARE_BASELINE 摘除：{stale}"
