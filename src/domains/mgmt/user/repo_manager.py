"""GitCode 仓库托管管理：获取管理员仓库、创建/删除 webhook"""

import gzip, http.client, json, math, random, re, time, urllib.request, urllib.error, urllib.parse, os, shutil, tempfile

import requests as _requests

from src.kernel.config import log
# Issue #6174：workflow 能力位键与「按需开关」的 rc cred_type 由 kernel 单一真源提供，
# 避免能力键名在 mgmt/routes/kernel 三处各写一份而漂移（同源口径）。
from src.kernel.credential_errors import (
    WORKFLOW_CAPABILITY_KEY,
    WORKFLOW_REQUIREMENT_CRED_TYPE,
)
# Issue #7632 CS1-14/CS2-05：四家 finder 的三态解析与异常类收敛到 kernel 单点。
from src.kernel.hook_lookup import (  # noqa: F401  (同名再导出，供既有 import 使用)
    CONFIG_URL_FIELD,
    HookLookupUncertain,
    hook_url,
    pick_hook_id,
)

#: 兼容旧名：`WebhookLookupUncertain` 原先定义在本模块，调用方与用例大量按旧名
#: 引用（`from ...repo_manager import WebhookLookupUncertain`），保留同一对象的别名。
WebhookLookupUncertain = HookLookupUncertain

# GitCode API 端点迁移：api.gitcode.com 上 /user/repos 和 /repos/... 已全部 404，
# 仓库相关 API 改走 gitcode.com（证书正常，不需要 verify=False）。
# /api/v5/user 仍在 api.gitcode.com 上可用（auth.py 单独使用）。
API_BASE = "https://gitcode.com/api/v5"

class UpstreamTimeoutError(RuntimeError):
    """上游 Git 平台 API 请求超时（Issue #1940，#2084 移植）。

    继承 RuntimeError：既有 ``except RuntimeError`` 调用点零改动兼容；
    ``str()`` 保持 "Cannot reach GitCode API: ..." / "Cannot reach GitHub API: ..." 格式。

    语义：请求已发出、响应未按时返回——上游可能已受理并落地（写操作不可盲重试），
    供写链路分流（写 504 uncertain / 读 502 维持）。
    """


class UpstreamAPIError(RuntimeError):
    """上游 Git 平台 API 返回 >=400（Issue #549）：携带真实 status_code / message。

    继承 RuntimeError：既有 `except RuntimeError` 调用点（add_collaborator /
    get_member_permission 等）零改动兼容；`str()` 保持
    "GitCode API {method} {url} failed ({code}): {message}" 格式，
    `_extract_http_code` 的 `\\((\\d{3})\\)` 正则与字符串判定不受影响。
    """

    def __init__(self, method: str, url: str, status_code: int, message: str,
                 provider: str = "GitCode", request_id: str = "",
                 headers=None):
        self.method = method
        self.url = url
        self.status_code = int(status_code)
        self.message = message or ""
        self.provider = provider
        # Issue #7347：PAT 403 → 同用户 OAuth 回落的结果标记（默认「未触发」）。
        # retry_uncertain=True 表示写请求的回落重试以 5xx/超时/网络异常告终——
        # 这次写可能已被上游受理，api 层据此按写超时契约（#1940/#2084）转 504 + uncertain。
        self.retry_uncertain = False
        self.retry_error = ""
        self.retry_status = 0
        # Issue #6045：保留上游 request-id（响应头优先，其次错误文本内嵌），
        # 供 repo_archived 结构化错误与失败证据留痕使用。
        try:
            from src.kernel.repo_archive import extract_request_id
            self.request_id = (str(request_id or "").strip()
                               or extract_request_id(self.message, headers))
        except Exception:  # noqa: BLE001 - 归因字段缺失不得影响异常语义
            self.request_id = str(request_id or "").strip()
        self.headers = headers
        super().__init__(
            f"{provider} API {method} {url} failed ({self.status_code}): {self.message}"
        )

class TemplateSourceUnavailable(RuntimeError):
    """模板源仓不可用（配置没写源平台 / 源平台无凭据 / 源仓已下线或无权限）。

    单独一类，供路由层把它翻成「换模板」的可读提示，而不是折成
    「仓库已创建但模板代码写入失败」的 502 裸文案。
    """


# 探测结论（PR #2502 审查 O1）：把「可读」与「不确定」分开。
# 旧实现让网络/未知一律返回 0（与「可读」同码），缺 source_platform 的存量模板在探测期
# 网络抖动时会被判定到错误平台：预检放行 → 建出空仓 → 下载器用错平台 → 502
# 「仓库已创建但模板源仓不可用」——正是本预检要消除的故障形态。
PROBE_READABLE = "readable"
PROBE_NOT_FOUND = "not_found"
PROBE_DENIED = "denied"
PROBE_INCONCLUSIVE = "inconclusive"

_NOT_FOUND_MARKERS = ("repository not found", "could not be found",
                      "does not exist", "not found")
_DENIED_MARKERS = ("could not read username", "authentication failed",
                   "permission denied", "access denied", "403", "401")


def _git_env() -> dict:
    """探针与真实下载共用的 git 执行环境（PR #2502 审查 O2）。

    **探针能读 = 真实下载能读**。若预检把 env 清成 `{"PATH": ..., "GIT_TERMINAL_PROMPT": "0"}`，
    就丢掉 https_proxy/no_proxy、HOME(~/.gitconfig)、SSL_CERT_FILE/GIT_SSL_CAINFO：
    需要出网代理的部署里探针恒「不确定」（预检形同虚设）；内网代理对未知路径回 404
    页面时，stderr 命中 not found 子串还会把可用模板判成源仓下线、400 拒掉。
    """
    _env = dict(os.environ)
    # 一律非交互：没有 TTY/credential helper 时让 git 立刻失败并给出明确错误，
    # 而不是尝试读密码（线上曾出现 "No such device or address"）
    _env["GIT_TERMINAL_PROMPT"] = "0"
    _env["GIT_ASKPASS"] = ""
    return _env


def _log_probe(probe_kind: str, source_platform: str, source_repo: str,
               verdict: str, elapsed_ms: int) -> None:
    """探测留痕（PR #2502 审查 C2）：判定直接决定「建仓 / 400 拒绝」，
    事后必须能从日志回答「探了哪个平台、什么方式、耗时多少、结论是什么」。
    不含 token、不含完整 URL（query_token 类鉴权把凭据放在 URL 上）。"""
    log.info(f"template source probe kind={probe_kind} platform={source_platform} "
             f"repo={source_repo} verdict={verdict} elapsed_ms={elapsed_ms}")


def _probe_source_repo(source_platform: str, source_repo: str) -> str:
    """探源仓可用性，**与真实下载方式一致**，返回 PROBE_* 四态。

    教训（2026-11-27）：先前用 api.gitcode.com/api/v5/repos 探测，对 `gh_mirrors/*`、
    `GitHub_Trending/*` 这类命名空间回 404，但仓其实活着（网页 200、ls-remote 正常）——
    用 API 当预检会把大量可用模板误判成死模板。GitCode 模板下载器本身就是
    shallow clone（`_download_gitcode_tarball`），所以预检也必须走 git 传输，
    只有 github 模板才是 api.github.com tarball，按其下载方式用 API 探。
    """
    if source_platform == "github":
        return _probe_source_repo_api(source_platform, source_repo)

    from src.domains.mgmt.user.db import get_global_bot_token_for
    token = get_global_bot_token_for(source_platform) or ""
    url = ""
    header = ""
    try:
        from src.domains.runtime import public as _rp
        url = _rp.clone_url(source_repo)
        if token:
            header = _rp.clone_auth_header(source_repo, token)
    except Exception:  # noqa: BLE001 运行时契约缺失时退回卡 host
        url = ""
    if not url:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(source_platform)
        host = (getattr(card, "host", "") or "").strip() if card is not None else ""
        if not host:
            raise TemplateSourceUnavailable(
                f"模板源平台 '{source_platform}' 未配置平台卡 host，无法预检源仓 {source_repo}")
        from src.kernel.repo_key import normalize_scheme
        scheme = normalize_scheme(getattr(card, "scheme", ""), "https")
        url = f"{scheme}://{host}/{source_repo}.git"

    import subprocess
    import time as _time
    cmd = ["git", "-c", "credential.helper="]
    if header:
        cmd += ["-c", f"http.extraheader={header}"]
    cmd += ["ls-remote", url, "HEAD"]
    _t0 = _time.monotonic()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, check=False,
                           timeout=upstream_timeout_seconds(), env=_git_env())
    except (subprocess.TimeoutExpired, FileNotFoundError) as _probe_err:
        _log_probe("git", source_platform, source_repo, PROBE_INCONCLUSIVE,
                   int((_time.monotonic() - _t0) * 1000))
        log.warning(f"precheck probe could not run for {source_repo} "
                    f"({source_platform}): {_probe_err}")
        return PROBE_INCONCLUSIVE
    _ms = int((_time.monotonic() - _t0) * 1000)
    if p.returncode == 0:
        _log_probe("git", source_platform, source_repo, PROBE_READABLE, _ms)
        return PROBE_READABLE
    text = f"{p.stdout}\n{p.stderr}".lower()
    if any(_m in text for _m in _NOT_FOUND_MARKERS):
        _log_probe("git", source_platform, source_repo, PROBE_NOT_FOUND, _ms)
        return PROBE_NOT_FOUND
    if any(_m in text for _m in _DENIED_MARKERS):
        _log_probe("git", source_platform, source_repo, PROBE_DENIED, _ms)
        return PROBE_DENIED
    _log_probe("git", source_platform, source_repo, PROBE_INCONCLUSIVE, _ms)
    log.warning(f"precheck probe inconclusive for {source_repo} ({source_platform}): "
                f"{text.strip()[:200]}")
    return PROBE_INCONCLUSIVE


def _probe_source_repo_api(source_platform: str, source_repo: str) -> str:
    """按平台卡 API 探一次（仅 github 模板使用——其下载器就是 api.github.com tarball）。"""
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(source_platform)
    api_base = (getattr(card, "api_base", "") or "").rstrip("/") if card is not None else ""
    if not api_base:
        raise TemplateSourceUnavailable(
            f"模板源平台 '{source_platform}' 未配置平台卡 api_base，无法预检源仓 {source_repo}")
    from src.domains.mgmt.user.db import get_global_bot_token_for
    token = get_global_bot_token_for(source_platform) or ""
    api_auth = getattr(card, "api_auth", "") or ""
    url = f"{api_base}/repos/{source_repo}"
    headers = {"User-Agent": "grape-template-precheck"}
    if api_auth == "query_token":
        url += f"?access_token={token}"
    elif api_auth == "bearer_header" and token:
        headers["Authorization"] = f"Bearer {token}"
    elif api_auth == "token_header" and token:
        headers["token"] = token
    elif api_auth == "private_token" and token:
        headers["PRIVATE-TOKEN"] = token
    import time as _time
    import urllib.request
    _t0 = _time.monotonic()
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers),
                timeout=upstream_timeout_seconds()) as resp:
            _code = getattr(resp, "status", 200) or 200
            _verdict = (PROBE_READABLE if _code == 200
                        else PROBE_NOT_FOUND if _code in (404, 410) else PROBE_DENIED)
            _log_probe("api", source_platform, source_repo, _verdict,
                       int((_time.monotonic() - _t0) * 1000))
            return _verdict
    except Exception as _probe_err:  # noqa: BLE001
        _code = getattr(_probe_err, "code", 0) or 0
        _verdict = {404: PROBE_NOT_FOUND, 410: PROBE_NOT_FOUND,
                    401: PROBE_DENIED, 403: PROBE_DENIED}.get(
                        int(_code or 0), PROBE_INCONCLUSIVE)
        _log_probe("api", source_platform, source_repo, _verdict,
                   int((_time.monotonic() - _t0) * 1000))
        if _verdict == PROBE_INCONCLUSIVE:
            log.warning(f"precheck api probe inconclusive for {source_repo} "
                        f"({source_platform}): {type(_probe_err).__name__}: {_probe_err}")
        return _verdict


def _resolve_template_source(template: dict, provider: str = "") -> tuple:
    """确定模板源平台，并带回本次探测结论：返回 (平台, verdict)。

    - 模板已声明 source_platform → (平台, None)，由调用方自己探一次；
    - 未声明 → 探测各在册平台，只有**可读**才算命中（(平台, readable)），调用方不必重探；
    - 探测「不确定」不参与平台判定 → ("", inconclusive)，交由调用方 fail-open 放行，
      避免按「先探 gitcode」的顺序猜错平台把 GitHub 仓用 gitcode 下载器拉成空仓；
    - 两平台都明确查不到 → 判定源仓已下线（抛 TemplateSourceUnavailable）。
    """
    sp = str(template.get("source_platform") or "").strip()
    if sp:
        return sp, None
    _tid = template.get("id", "")
    source_repo = (template.get("source_repo") or template.get("clone_url") or "").strip()
    if not source_repo:
        raise TemplateSourceUnavailable(f"模板 '{_tid}' 缺少 source_repo / clone_url 配置")
    source_repo = source_repo.removesuffix(".git")
    from src.domains.runtime.public import list_vcs_platforms
    _known = set(list_vcs_platforms())
    _inconclusive = []
    for _p in ("gitcode", "github"):
        if _p not in _known:
            continue
        _verdict = _probe_source_repo(_p, source_repo)
        if _verdict == PROBE_READABLE:
            log.warning(
                f"template '{_tid}' missing source_platform; source repo found on "
                f"'{_p}' — proceeding, backfill recommended")
            return _p, _verdict
        if _verdict == PROBE_INCONCLUSIVE:
            _inconclusive.append(_p)
    if _inconclusive:
        log.warning(
            f"template '{_tid}' missing source_platform; probes inconclusive on "
            f"{_inconclusive} — skipping precheck, the real download will report the "
            f"actual error")
        return "", PROBE_INCONCLUSIVE
    raise TemplateSourceUnavailable(
        f"模板源仓已下线或不存在: {source_repo}（模板 '{_tid}' 未声明 source_platform，"
        "且 GitCode/GitHub 两平台均查不到该源仓）。请换用其他模板或联系管理员更新该模板")


def resolve_template_source_platform(template: dict, provider: str = "") -> str:
    """确定模板源平台（显式声明优先；缺失时探测），见 `_resolve_template_source`。"""
    _platform, _verdict = _resolve_template_source(template, provider)
    return _platform


def precheck_template_source(template: dict, provider: str = "") -> None:
    """「从模板创建」前的源仓可用性预检（fail-closed，别先建出空仓再 502）。

    校验：源平台是否声明、该平台是否有可用凭据、源仓是否可读。
    只在**明确**不可用（源仓已下线/不存在）时抛 TemplateSourceUnavailable；
    无权限与网络类不确定一律放行（预检只拿全局 bot token，而私有源仓的真实下载可能
    走另一条凭据链——拿不准就交给真实下载环节，误拦比漏拦更贵）。
    provider 是目标平台；源平台与目标平台相同时允许复用目标平台凭据。
    """
    if not isinstance(template, dict):
        raise TemplateSourceUnavailable("模板配置缺失")
    if (template.get("source") or "git") == "local":
        return
    _tid = template.get("id", "")
    source_platform = str(template.get("source_platform") or "").strip()
    source_repo = (template.get("source_repo") or template.get("clone_url") or "").strip()
    if not source_repo:
        raise TemplateSourceUnavailable(f"模板 '{_tid}' 缺少 source_repo / clone_url 配置")
    source_repo = source_repo.removesuffix(".git")

    _verdict = None
    if not source_platform:
        source_platform, _verdict = _resolve_template_source(template, provider)
        if not source_platform:
            log.info(f"precheck=inconclusive template={_tid} provider={provider} "
                     f"reason=source_platform_unknown")
            return

    from src.domains.mgmt.user.db import get_global_bot_token_for
    if not (get_global_bot_token_for(source_platform) or "") and source_platform != provider:
        raise TemplateSourceUnavailable(
            f"模板源平台 '{source_platform}' 缺少可用凭据（全局 bot token），"
            f"无法拉取源仓 {source_repo}；请配置该平台 bot token 后重试")

    # 缺 source_platform 时平台判定那一步已经探过了（本次只探一次，别把「最坏 3 次探测」
    # 变成 4 次）
    _verdict = _verdict or _probe_source_repo(source_platform, source_repo)
    if _verdict == PROBE_READABLE:
        log.info(f"precheck=pass template={_tid} provider={provider} "
                 f"source_platform={source_platform}")
        return
    if _verdict == PROBE_NOT_FOUND:
        log.info(f"precheck=block template={_tid} provider={provider} "
                 f"source_platform={source_platform} verdict={_verdict}")
        raise TemplateSourceUnavailable(
            f"模板源仓已下线或不存在: {source_repo}（{source_platform}）。"
            "请换用其他模板，或联系管理员更新该模板源仓")
    log.info(f"precheck=inconclusive template={_tid} provider={provider} "
             f"source_platform={source_platform} verdict={_verdict}")
    log.warning(
        f"precheck_template_source: {source_platform} probe verdict={_verdict} for "
        f"{source_repo}, continuing (private source or network — do not block)")


def upstream_timeout_seconds(default: float = 25.0) -> float:
    """上游 Git 平台请求超时（秒）——Issue #2084（#2084 移植）超时错开。

    - `GRAPE_UPSTREAM_TIMEOUT_SECONDS` 环境变量可调（运行时逐次读取，改配置即时生效）；
    - 默认 25s **严格小于** CLI 客户端 30s：上游慢响应时服务端先超时返回
      可判定的 504 uncertain + request_id + 回读指引（#1940 写超时语义），
      而不是与客户端 30s 同值竞速让调用方先本地断开（eval-F10「客户端先断」）；
    - 非法值/非正值回落默认（配置错误不打瘫上游客户端）。
    """
    raw = os.environ.get("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    return v if v > 0 else default


# Issue #7347：上游把「无仓库作用域的 PAT」当匿名处理的 403 特征（GitCode 实测
# `{"error_code_name":"UN_KNOW","error_message":"403 Forbidden - Unauthorized access"}`）。
# CS3-08 复审：英文特征串是上游**辨识度最高的匿名签名**，直接命中即可；
# 裸「未授权」单独出现时区分度低（可能只是文案里的一句话），必须同时带 403 才算数，
# 避免把「账号/仓库权限不足」的中文提示误判成「令牌无作用域」而多打一次上游。
_PAT_SCOPE_DENIED_HINTS = ("un_know", "unauthorized access")
_PAT_SCOPE_DENIED_WEAK_HINTS = ("未授权",)


def _repo_key_from_api_url(url: str, provider: str) -> str:
    """从上游 API URL 取 ``<provider>:<owner>/<repo>``（取不到就空串，仅用于审计字段）。

    CS1-18 复审：provider 由**调用方显式传入**，不再按主机名子串猜平台——回落只接在
    GitCode 的两条通道上，猜出来的 github/gitee/gitlab 分支既不可达，也会把自建域名
    （github.<corp>、自建 GitLab）错标成 gitcode。
    """
    try:
        import re as _re
        m = _re.search(r"/repos/([^/]+)/([^/?#]+)", str(url or ""))
        if not m:
            return ""
        return f"{provider}:{m.group(1)}/{m.group(2)}"
    except Exception:  # noqa: BLE001 - 审计字段派生失败不影响主流程
        return ""


def _audit_pat_scope_fallback(token, url: str, ok: bool, write: bool = False) -> None:
    """记一条「PAT 无仓库作用域 → 回落 OAuth」的凭据使用审计（只增不改，失败不阻断）。

    用于事后盘点「谁还在用弱 PAT」：operation 区分 ok / failed，user_id 是凭据归属者，
    repo_key 是本次打到的仓库。走既有 credential_usage_log 异步队列，主流程零阻塞。

    CS8-08 复审（隐性契约显式化）：本审计**只到用户级**——``credential_id`` 恒为空串，
    因为取令牌的层（``get_user_token_for`` → ``get_credential``）只返回凭据内容、不返回
    凭据行 id。同一用户有多条 PAT 时本审计无法指认是哪一条；要指认需把凭据行 id 与令牌
    一起上移（与「凭据替换」决策同源），当前刻意不做，避免为此改动取令牌契约。
    """
    try:
        from src.kernel.persistence.credential_usage_log import log_usage
        log_usage(
            "",
            user_id=str(getattr(token, "user_id", "") or ""),
            credential_kind="user_credentials",
            operation="pat_403_oauth_fallback_" + ("ok" if ok else "failed"),
            # 读写分开记：写请求被同一账号的登录授权「代做」必须事后可查（#7347 需求口径
            # 就是读写都要回落）。operation 值保持不变——告警与「谁还在用弱 PAT」的既有
            # 查询按 operation 精确匹配；写与否放进 executor_context，那里本来就没有
            # 精确匹配的消费方。
            executor_context="vcs_proxy_write" if write else "vcs_proxy",
            repo_key=_repo_key_from_api_url(url, "gitcode"))
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断业务（与 log_usage 自身语义一致）
        log.debug(f"pat_403_fallback audit skipped: {e}")


def _note_unmatched(token, text: str) -> None:
    """记一次「403 但报文不像匿名」的未命中（同一令牌对象只记一次）。

    这不是错误：真实权限拒绝就该不重试。计量它只为回答「回落是不是已经不生效了」——
    上游改文案时，ok/failed 会掉到 0 而本序列上涨。
    """
    try:
        if getattr(token, "_pat_fb_unmatched", False):
            return
        token._pat_fb_unmatched = True
    except Exception:  # noqa: BLE001 - 只读令牌打不了标记时照常计量
        pass
    try:
        from src.kernel.pat_fallback_metrics import record as _record
        _record("unmatched")
    except Exception as e:  # noqa: BLE001
        log.debug(f"pat_403_fallback unmatched metric skipped: {e}")
    log.debug(f"pat_403_fallback_unmatched user={getattr(token, 'user_id', '') or '-'} "
              f"excerpt={(text or '')[:120]!r}")


def pat_403_fallback_token(token, status_code, message) -> str:
    """Issue #7347：上游 403 且本次凭据是「凭据域 PAT」→ 返回同一用户的备用令牌。

    背景：平台取用户令牌的解析序是「① 凭据域 PAT 优先 → ② 登录域 OAuth 兜底」，但两条
    令牌的上游权限并不等价——用户手工建的 PAT 可能只带身份、没有仓库作用域
    （`GET /user` 200、`GET /user/repos` 200，但读 issue/评论/PR 一律 403，公开仓也 403），
    上游返回体与完全匿名请求逐字一致。此时把 403 解释成「账号没权限」会把人引去改仓库
    成员关系，而真正的处置是「换一条有仓库作用域的令牌」。

    只在以下前提下返回备用令牌（其余一律返回空串 = 行为与改动前完全一致）：
      - 403；
      - token 明确标注 ``credential_kind == "pat"`` 且带惰性备用回调；
      - 403 既不是「仓库已归档」（CH.00905403 等特征）也不是「账号安全策略」——这两类与
        令牌无关，重试用另一条令牌也不会好，只会多打一次上游；
      - 备用令牌存在且与当前令牌不同。
    写操作在 403 下必然未落地，因此重试对 POST/PUT/PATCH/DELETE 同样安全。

    可关闭：``GRAPE_PAT_403_OAUTH_FALLBACK=0``（或 false/off/no）→ 任何 403 都不回落，
    行为退回未引入本机制之前的样子（回滚不需要改代码）。
    """
    if str(os.environ.get("GRAPE_PAT_403_OAUTH_FALLBACK", "1")).strip().lower() in (
            "0", "false", "off", "no"):
        return ""
    try:
        if int(status_code or 0) != 403:
            return ""
    except Exception:
        return ""
    if str(getattr(token, "credential_kind", "") or "") != "pat":
        return ""
    text = str(message or "")
    try:
        from src.kernel.repo_archive import classify as _archive_classify
        if _archive_classify(403, text):
            return ""
    except Exception as e:  # noqa: BLE001 - 分类器不可用不得成为重试的阻塞理由
        log.debug(f"pat_403_fallback: archive classify skipped: {e}")
    try:
        from src.kernel.account_security import is_account_security_blocked
        if is_account_security_blocked(403, text):
            return ""
    except Exception as e:  # noqa: BLE001
        log.debug(f"pat_403_fallback: account security classify skipped: {e}")
    # 只认「这条令牌根本没被当作有权限的凭据」这一种 403 形态（上游把请求当匿名处理）。
    # 真实的仓库权限拒绝（需要维护者权限 / CH.xxx 业务码等）不重试——换令牌也不会过，
    # 只会多打一次上游并掩盖原始原因。
    getter = getattr(token, "pat_fallback", None)
    if not callable(getter):
        return ""
    _low = text.lower()
    _signature = any(_hint in _low for _hint in _PAT_SCOPE_DENIED_HINTS) or (
        any(_hint in text for _hint in _PAT_SCOPE_DENIED_WEAK_HINTS) and "403" in text)
    if not _signature:
        # 403 + 是 PAT + 有备用令牌，但报文不像「匿名」→ 按真实权限拒绝处理，不重试。
        # 单独计量：上游哪天改文案，ok/failed 会归零而这条会涨，判据漂移才看得见。
        _note_unmatched(token, text)
        return ""
    try:
        alt = str(getter() or "")
    except Exception as e:  # noqa: BLE001 - 备用令牌取不到就按原样失败
        log.warning(f"pat_403_fallback: alternate token lookup failed: {e}")
        return ""
    return "" if not alt or alt == str(token) else alt


def retry_pat_scope_403(method: str, url: str, token, resp, send):
    """Issue #7347 回落的**唯一入口**（JSON 与 form 两条通道共用）。

    架构守护 A8：此前 JSON 通道（`_req`）与 form 通道（`gitcode_req_form`）各自实现一份
    「判据 → 日志 → 审计 → 异常重建」，四处都要人工同步，且 form 侧重抛的异常不带响应头
    （`request-id` 留证只剩 JSON 侧）。现在判据、留痕、审计、指标、异常重建全在本函数内，
    两个通道只传自己的发送回调。

    返回 send(备用令牌) 的结果；判据未命中返回 ``None``（调用方按原样抛原始 403）。

    回落再次失败时抛原始 403（带上游响应头），失败状态码与报文与首个 403 一致；
    例外是**写请求**且重试以 5xx/超时/网络异常告终：那时写可能已在上游落地，
    异常带 ``retry_uncertain``，由 api 层按写超时契约（#1940/#2084）转 504 + uncertain。
    读请求无副作用，始终维持原 403。
    """
    _alt = pat_403_fallback_token(token, resp.status_code, resp.text)
    if not _alt:
        return None
    _path = str(url).split("?", 1)[0]
    _is_write = str(method).upper() != "GET"
    # 一次逻辑请求（如一次全量翻页 = 多个上游请求）只留一条 WARNING、一行审计、
    # 一个「受影响请求」计数；每次回落仍各记一个 attempt 计数。
    _first = _mark_first_fallback(token)
    _line = (f"pat_403_fallback_oauth method={method} path={_path} status=403 "
             f"write={1 if _is_write else 0} "
             f"reason=pat_without_repo_scope user={getattr(token, 'user_id', '') or '-'}")
    if _first:
        log.warning(_line)
    else:
        log.debug(_line + " repeat=1")
    try:
        _data = send(_alt)
    except Exception as _fe:  # noqa: BLE001 - 回落只为「救回成功」
        # 回落再次失败：**读请求**对外错误与改动前逐字一致（同一个 403 + 上游原文），
        # 不把备用令牌那条的新错误（可能是 404/其它状态码）透出去；写请求若重试以
        # 5xx/超时/网络异常告终，由下方 `retry_uncertain` 标记交给 api 层转 504 + uncertain。
        log.warning(f"pat_403_fallback_failed method={method} path={_path} "
                    f"write={1 if _is_write else 0} "
                    f"err={type(_fe).__name__} status={getattr(_fe, 'status_code', '')} "
                    f"user={getattr(token, 'user_id', '') or '-'}")
        if _first:
            _audit_pat_scope_fallback(token, url, ok=False, write=_is_write)
        _record_fallback_metric(ok=False, token=token)
        _orig = UpstreamAPIError(method, url, resp.status_code, resp.text,
                                 headers=getattr(resp, "headers", None))
        # 写请求的「可能已落地」：首个 403 确实表示未被受理，但重试用的是另一条凭据，
        # 若它返回 5xx / 超时 / 网络异常，这次写**可能已被上游受理**、只是结果没回来。
        # 此时仍对外报 403「未被受理」会诱导客户端重复提交（重复标签/重复评论），
        # 故打 retry_uncertain 标记，由 api 层按既有写超时契约（#1940/#2084）转成
        # 504 + uncertain + request_id + 回读指引。读请求无副作用，维持原 403 不变。
        _fe_status = getattr(_fe, "status_code", None)
        if str(method).upper() != "GET" and (_fe_status is None or int(_fe_status) >= 500):
            _orig.retry_uncertain = True
            _orig.retry_error = type(_fe).__name__
            _orig.retry_status = _fe_status if _fe_status is not None else 0
        raise _orig
    if _first:
        _audit_pat_scope_fallback(token, url, ok=True, write=_is_write)
    _record_fallback_metric(ok=True, token=token)
    # Issue #7347：救回来的同时把「本次用了备用凭据」带上去，端点据此给用户一次提示——
    # 否则静默兜底会让用户永远不知道要修那条 PAT。只记「谁」，仓库/平台由端点按自己的
    # owner/repo 补全（URL 里的 owner-only 形态拼不出可信 repo_key，见 _repo_key_from_api_url）。
    try:
        from src.kernel.pat_fallback_notice import record_notice as _notice
        _notice(getattr(token, "user_id", ""))
    except Exception as e:  # noqa: BLE001 - 提示失败不影响救回本身
        log.debug(f"pat_403_fallback notice skipped: {e}")
    return _data


def _claim_once(token, attr: str) -> bool:
    """在同一令牌对象上把 ``attr`` 标记为已用，返回本次是否为首次。

    令牌对象 ≈ 一次调用链（``get_user_token_for`` 每次取值新建，翻页循环里复用同一个），
    所以这是「按逻辑请求去重」的可用近似。拿不到可写令牌时按「每次都记」处理：
    多一条日志或一次计数可以接受，吞掉信号不行。
    """
    try:
        if getattr(token, attr, False):
            return False
        setattr(token, attr, True)
        return True
    except Exception:  # noqa: BLE001
        return True


def _mark_first_fallback(token) -> bool:
    """本次是否为该令牌对象上的第一次回落（决定日志与审计行是否落）。"""
    return _claim_once(token, "_pat_fb_logged")


def _record_fallback_metric(ok: bool, token=None) -> None:
    """回落结果 → Prometheus 计数（A13：静默兜底必须可观测；失败不阻断）。

    两个口径同时记：
      - attempt（``_record``）：每次 HTTP 回落 +1，用于诊断放大倍数；
      - logical request（``_record_request``）：同一令牌对象上每个 outcome 至多 +1，用于告警。

    request 口径按**结果**记，不按「第几次尝试」记：同一调用链里先救回、后失败的，
    ``failed`` 必须记上——否则挂在该计数器上的失败告警对多页读整段静默。代价是
    「既有救回又有失败」的链在 ok / failed 各计一次；宁可多计一次，不可漏报失败。
    """
    _outcome = "ok" if ok else "failed"
    try:
        from src.kernel.pat_fallback_metrics import record as _record
        _record(_outcome)
        from src.kernel.pat_fallback_metrics import record_request as _record_request
        if _claim_once(token, "_pat_fb_req_" + _outcome):
            _record_request(_outcome)
    except Exception as e:  # noqa: BLE001
        log.debug(f"pat_403_fallback metric skipped: {e}")


def _req(method: str, url: str, token: str = "", body: dict | None = None,
         with_headers: bool = False):
    """``with_headers=True`` 时返回 ``(data, headers)``。

    分页拉列表要读响应头的 ``total_count`` 才知道上游一共给了多少条（去重后条数
    少于它即说明有页漏了），所以这个入参由调用方按需打开。
    """
    import time as _time
    _t0 = _time.monotonic()
    _log_path = urllib.parse.urlparse(url).path or "/"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        if method == "GET":
            resp = _requests.get(url, headers=headers, timeout=upstream_timeout_seconds())
        elif method == "POST":
            resp = _requests.post(url, json=body, headers=headers, timeout=upstream_timeout_seconds())
        elif method == "DELETE":
            resp = _requests.delete(url, headers=headers, timeout=upstream_timeout_seconds())
        elif method == "PUT":
            resp = _requests.put(url, json=body, headers=headers, timeout=upstream_timeout_seconds())
        elif method == "PATCH":
            resp = _requests.patch(url, json=body, headers=headers, timeout=upstream_timeout_seconds())
        else:
            raise ValueError(f"Unsupported method: {method}")
        if resp.status_code >= 400:
            # Issue #7347：凭据域 PAT 没有仓库作用域时上游 403（与匿名同体）→ 用同一用户的
            # OAuth 令牌重试一次（403 表示未被受理，写操作重试安全）；仍失败则按原样抛原始错误。
            # 判据/留痕/审计/指标/异常重建都在共享入口里（架构守护 A8）。
            _retried = retry_pat_scope_403(
                method, url, token, resp,
                lambda _t: _req(method, url, _t, body, with_headers=with_headers))
            if _retried is not None:
                # 回落成功时同样带上响应头：调用方按 total_count 校验条数的，
                # 拿到 None 会把校验当成「上游没报数」静默跳过。
                return _retried
            # Issue #549: 上游真实状态码透传（不截断 message），供 _vcs_req 分流
            # Issue #6045：一并保留上游 request-id（响应头），供 repo_archived 留证。
            raise UpstreamAPIError(method, url, resp.status_code, resp.text,
                                   headers=getattr(resp, "headers", None))
        log.info(f"vcs upstream gitcode {method} {_log_path} -> {resp.status_code} "
                 f"{(_time.monotonic() - _t0) * 1000:.0f}ms")
        data = resp.json() if resp.text.strip() else {}
        return (data, getattr(resp, "headers", None)) if with_headers else data
    except _requests.exceptions.RequestException as e:
        raise RuntimeError(f"Cannot reach GitCode API: {e}")

def _check_collaborator_admin(api_token: str, owner: str, repo: str, username: str) -> bool:
    """调 /collaborators/{username}/permission 接口精确判断管理/维护权限。

    GitCode 实测坑：该接口返回的复数 ``permissions.admin`` 恒为 false
    （维护者 access_level=40 时同样是 false），不能用于判定是否能托管。
    真实权限看同接口的：
      - ``access_level``：30=开发者(Developer) / 40=维护者(Maintainer) / >=50=管理员
      - 单数 ``permission`` 字符串："write"(开发者) / "admin"(维护者及以上)
    因此按 access_level>=40 判定（维护者及以上可托管），单数 permission 与
    复数 permissions.admin 作兜底兼容。
    """
    if not username:
        return False
    # 项目所有者直接有完全权限
    if username == owner:
        return True
    url = f"{API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}/permission"
    try:
        data = _req("GET", url, api_token)
    except RuntimeError:
        return False
    try:
        access_level = int(data.get("access_level", 0) or 0)
    except (TypeError, ValueError):
        access_level = 0
    if access_level >= 40:  # Maintainer(40) / Admin(>=50)
        return True
    if str(data.get("permission", "") or "").lower() == "admin":
        return True
    perm = data.get("permissions") or {}
    return bool(perm.get("admin")) if isinstance(perm, dict) else False

# GitCode 成员权限枚举（官方 API：PUT /collaborators/{username} body 用单数字段 permission）
# 参与者→pull，开发者→push，仓库维护者→admin，自定义角色→customized
_PERMISSION_TO_GITCODE = {
    "maintainer": "admin",
    "admin": "admin",
    "developer": "push",
    "push": "push",
    "member": "pull",
    "reporter": "pull",
}

def add_collaborator(api_token: str, owner: str, repo: str, username: str,
                     permission: str = "maintainer") -> tuple[bool, str]:
    """将用户添加为仓库协作者（GitCode 邀请制：创建邀请，需对方接受）。

    注意：
      - api_token 必须是仓库所有者/管理员的 token（GitCode 拒绝用 bot 自己 token 邀请自己）。
      - GitCode PUT body 字段名是单数 `permission`，枚举值：pull/push/admin/customized。
      - 已存在成员 / 已被邀请（400"已是成员"）视为成功（幂等）。
      - 不再静默降级：maintainer 邀请失败直接返回 (False, error_detail)，由调用方决定是否拒绝托管。
    返回：(True, "") 成功；(False, error_detail) 失败——error_detail 为友好错误文案。
    """
    if not username or not api_token:
        return False, "Token 或用户名缺失"
    gitcode_perm = _PERMISSION_TO_GITCODE.get((permission or "").lower(), permission)
    url = f"{API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _req("PUT", url, api_token, {"permission": gitcode_perm})
        return True, ""
    except RuntimeError as e:
        # 已是成员 / 已被邀请（幂等成功）
        if any(k in str(e) for k in ("已经是项目中的成员", "已经是", "已存在", "已被邀请", "已邀请", "已经邀请")):
            return True, ""
        # 提取 HTTP code 做差异化提示
        code = _extract_http_code(e)
        if code == 401:
            err = "GitCode Token 已过期，请重新登录后再试"
        elif code == 403:
            err = "无权限操作，请确认你是仓库管理员"
        elif code == 404:
            err = f"仓库 {owner}/{repo} 不存在"
        elif code in (500, 502, 503, 504):
            err = "GitCode 服务暂时不可用，请稍后重试"
        elif code == 429:
            err = "GitCode API 调用过于频繁，请稍后重试"
        else:
            err = f"邀请失败（HTTP {code}）" if code else f"邀请失败: {e}"
        log.warning(f"add_collaborator failed: {e}")
        return False, err

def remove_collaborator(api_token: str, owner: str, repo: str, username: str) -> bool:
    """将用户从仓库协作者移除。返回是否成功（用户不在时视为成功）。

    注意：api_token 必须是仓库所有者/管理员的 token。
    """
    if not username or not api_token:
        return False
    url = f"{API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _req("DELETE", url, api_token)
        return True
    except RuntimeError as e:
        # 404（用户本就不是协作者）视为成功
        if "404" in str(e):
            return True
        return False

def _req_query(method: str, path: str, token: str, params: dict | None = None,
               body: dict | None = None) -> dict:
    """GitCode 定制化接口请求：凭据用 query 参数 access_token（非 Bearer header）。

    用于 /api/v5/user/invite 系列接口（仅全局 bot grape_bot 可调用）。
    """
    if params is None:
        params = {}
    params["access_token"] = token
    query = urllib.parse.urlencode(params)
    url = f"{API_BASE}{path}?{query}"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=upstream_timeout_seconds()) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        raise UpstreamAPIError(method, path, e.code, raw)
    except urllib.error.URLError as e:
        raise RuntimeError(f"Cannot reach GitCode API: {e.reason}")

def list_user_invites(token: str, page: int = 1, per_page: int = 100) -> list[dict]:
    """查询当前 token 用户的项目邀请列表（GET /api/v5/user/invite）。

    返回 content 列表，每项含 source_name(owner/repo)、invitation_token、
    user_role、inviter_username、expires_at 等。
    """
    data = _req_query("GET", "/user/invite", token,
                      {"page": page, "per_page": min(per_page, 100)})
    content = data.get("content", []) if isinstance(data, dict) else []
    return content if isinstance(content, list) else []

def accept_project_invite(token: str, invitation_token: str) -> bool:
    """接受项目邀请（POST /api/v5/user/invite/accept）。"""
    if not token or not invitation_token:
        return False
    try:
        _req_query("POST", "/user/invite/accept", token,
                   {"invitation_token": invitation_token})
        return True
    except RuntimeError as e:
        log.warning(f"accept_project_invite failed: {e}")
        return False

def reject_project_invite(token: str, invitation_token: str) -> bool:
    """拒绝项目邀请（POST /api/v5/user/invite/reject）。"""
    if not token or not invitation_token:
        return False
    try:
        _req_query("POST", "/user/invite/reject", token,
                   {"invitation_token": invitation_token})
        return True
    except RuntimeError as e:
        log.warning(f"reject_project_invite failed: {e}")
        return False

def accept_invite_for_repo(token: str, owner: str, repo: str) -> bool:
    """查询邀请列表，找到匹配 owner/repo 的邀请并接受。返回是否成功。

    用于全局 bot（grape_bot）被邀请加入托管仓库后自动同意。
    """
    if not token or not owner or not repo:
        return False
    try:
        invites = list_user_invites(token, per_page=100)
    except RuntimeError as e:
        log.warning(f"accept_invite_for_repo: list invites failed: {e}")
        return False
    target = f"{owner}/{repo}"
    for inv in invites:
        source = inv.get("source_name", "") or ""
        if source.lower() == target.lower():
            inv_token = inv.get("invitation_token", "")
            if inv_token:
                return accept_project_invite(token, inv_token)
    log.info(f"accept_invite_for_repo: no matching invite for {target} (total={len(invites)})")
    return False

def _extract_http_code(err: Exception) -> int:
    """从异常提取上游 HTTP 状态码：优先 UpstreamAPIError.status_code，正则兜底。"""
    code = getattr(err, "status_code", 0)
    if code:
        return int(code)
    import re
    m = re.search(r"\((\d{3})\)", str(err))
    return int(m.group(1)) if m else 0

# 可重试的限流/服务端瞬时错误
_RETRYABLE_CODES = {429, 500, 502, 503, 504}

def get_member_permission_status(token: str, owner: str, repo: str, username: str,
                                 _retries: int = 3) -> dict:
    """带上游状态码的成员权限查询：``{"status": int, "data": dict | None}``。

    Issue #5464 复审 CS3-01：`get_member_permission` 把确定性 403/404 吞成 None，
    调用方无法区分「明确无权限」与「没探到」，导致「机器人已被移出仓库」被当成
    瞬时故障。本函数保留真实状态码（200/401/403/404，网络错误为 0），限流/5xx
    重试耗尽仍抛 `_RateLimitedError`（语义与旧函数一致）。
    """
    if not username or not token:
        return {"status": 0, "data": None}
    import time
    url = f"{API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}/permission"
    last = None
    for i in range(_retries):
        try:
            return {"status": 200, "data": _req("GET", url, token)}
        except RuntimeError as e:
            code = _extract_http_code(e) or 0
            if code in _RETRYABLE_CODES or "too large" in str(e) or "429" in str(e):
                log.warning(f"get_member_permission rate-limited (code={code}), retry {i + 1}/{_retries}: {e}")
                last = e
                time.sleep(2 ** i)
                continue
            log.warning(f"get_member_permission failed: {e}")
            return {"status": code, "data": None}
    raise _RateLimitedError(f"GitCode API rate limited: {last}",
                            headers=getattr(last, "headers", None))


def get_member_permission(token: str, owner: str, repo: str, username: str,
                          _retries: int = 3) -> dict | None:
    """查看仓库成员权限详情（GET /collaborators/{username}/permission）。

    token 传全局 bot token（grape_bot 自查自身权限）。
    返回含 access_level（30=Developer，40=Maintainer）、role_name、permission 等。
    429/5xx 退避重试（1s/2s/4s）；确定性失败（403/404 等）返回 None。
    （需要区分「确认无权限」时用 `get_member_permission_status`，本函数保持旧契约。）
    """
    res = get_member_permission_status(token, owner, repo, username, _retries=_retries)
    return res["data"] if res["status"] == 200 else None

class _RateLimitedError(RuntimeError):
    """GitCode API 限流标记（重试耗尽后抛出），调用方可捕获以提示「稍后重试」。

    Issue #6160 复审：保留触发限流的那次上游响应头（`headers`，可能为 None），
    让 `_vcs_error_map.upstream_retry_after` 能读到真实的 `Retry-After`——
    只在报文里拼文本会让「等待时长取上游头」失效、恒回落 60s 兜底。
    """

    def __init__(self, message, headers=None):
        super().__init__(message)
        self.headers = headers

# 组织仓补拉阶段数值口径（架构闸 B2 五源）：
# - 组织数默认 20、每组织页数默认 10：无上游或业务数值来源，待实测登记
#   （用户组织成员数与组织仓库规模分布，登记见 docs/issue-7871/pending-values.md）；
#   可用 env 覆盖，部署侧按实测调整。
# - 阶段 deadline 默认 20s：取自 routes/repos.py::MEMBER_REFRESH_DEADLINE 默认值
#   （同为单轮 member 回源量级估算，见该处 L2 登记），让 /repos/sync 同步路径也有上界；
#   <=0 显式关闭时该阶段不受时间预算约束。
_ORG_REPO_BACKFILL_MAX_ORGS_DEFAULT = 20
_ORG_REPO_BACKFILL_MAX_PAGES_DEFAULT = 10
_ORG_REPO_BACKFILL_DEADLINE_DEFAULT = 20.0


def _org_backfill_env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning(f"invalid {name} {raw!r}, fallback to {default}")
        return default
    if value < low:
        return low
    return min(value, high)


def _org_backfill_max_orgs() -> int:
    return _org_backfill_env_int("USER_REPO_ORG_BACKFILL_MAX_ORGS",
                                 _ORG_REPO_BACKFILL_MAX_ORGS_DEFAULT, low=1, high=200)


def _org_backfill_max_pages() -> int:
    return _org_backfill_env_int("USER_REPO_ORG_BACKFILL_MAX_PAGES",
                                 _ORG_REPO_BACKFILL_MAX_PAGES_DEFAULT, low=1, high=200)


def _org_backfill_deadline() -> float | None:
    raw = str(os.environ.get("USER_REPO_ORG_BACKFILL_DEADLINE", "") or "").strip()
    if not raw:
        return _ORG_REPO_BACKFILL_DEADLINE_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        log.warning(f"invalid USER_REPO_ORG_BACKFILL_DEADLINE {raw!r}, "
                    f"fallback to {_ORG_REPO_BACKFILL_DEADLINE_DEFAULT:.1f}s")
        return _ORG_REPO_BACKFILL_DEADLINE_DEFAULT
    if value <= 0:
        return None
    return value


def fetch_repos_with_role(api_token: str, *, with_status: bool = False):
    """获取用户的项目成员仓库，标注 is_admin。
    仓库所有者 | 组织管理员 → is_admin=True
    维护者 → is_admin=False
    返回：[{"full_name": "owner/repo", "owner": "owner", "name": "repo", "is_admin": bool}, ...]

    优化（避免 N+1）：GitCode /user/repos 列表响应已含 `permission` 字段
    （{pull, push, admin} 布尔），直接用它判定管理员，不再对每个仓库单独调
    collaborator permission API。

    ``with_status=True`` 时返回 ``(repos, status)``，``status`` 形如
    ``{"degraded": bool, "reasons": [...]}``：组织补拉任何降级（组织发现异常、
    单组织异常、deadline、page_limit、reported_total 未取满、orgs 非 list）都会
    置 ``degraded=True``。默认 ``with_status=False`` 仍返回 list（向后兼容）。
    """
    if not api_token:
        raise RuntimeError("GitCode API Token 未配置")
    # deadline 起算点前移到 /user/repos 拉取之前：外层 wait 预算从更早开始，
    # 阶段内已用时间必须计入预算，否则内层尾部预算会被外层先截断。
    stage_started = time.monotonic()
    status: dict = {"degraded": False, "reasons": []}

    def _mark_degraded(reason: str) -> None:
        status["degraded"] = True
        status["reasons"].append(reason)
    # 获取当前用户身份
    current_user = ""
    try:
        user_data = _req("GET", f"{API_BASE}/user", api_token)
        current_user = user_data.get("login", "")
    except RuntimeError:
        pass
    repos: list[dict] = []
    seen: set[str] = set()
    expected = 0
    page = 1

    def _absorb(items: list, *, filter_no_pull: bool = False) -> None:
        for r in items:
            full_name = r.get("full_name", "")
            if not full_name or "/" not in full_name:
                continue
            if full_name in seen:
                continue
            # 所有者或 permission.admin=true → 管理员（列表响应已含权限，无需额外 API）
            perm = r.get("permission") or {}
            # Issue #7871 权限反例：组织仓若显式声明无 pull 权限（如
            # permission={pull:false,push:false,admin:false}）必须过滤，否则
            # 无权限用户会多出可见仓；permission 缺失/非 dict 时保持兼容不误杀。
            if (filter_no_pull and isinstance(perm, dict)
                    and "pull" in perm and not perm.get("pull")):
                continue
            seen.add(full_name)
            if not repos:
                log.info(f"First repo: {r.get('full_name')}, owner={r.get('owner')}")
            owner_obj = r.get("owner", {})
            owner_login = owner_obj.get("login", "") if isinstance(owner_obj, dict) else ""
            release_owner = full_name.split("/", 1)[0]
            is_admin = bool(perm.get("admin")) if isinstance(perm, dict) else False
            if current_user and owner_login and current_user == owner_login:
                is_admin = True
            repos.append({"full_name": full_name, "owner": release_owner,
                          # GitCode name 是显示名（可≠URL path，如 shelltest 显示 skillstest），
                          # URL 语义必须用 full_name 拆分——下游拼 gitcode.com/{owner}/{name} 链接
                          "name": full_name.split("/", 1)[1], "is_admin": is_admin,
                          "created_at": r.get("created_at", "") or ""})

    # 不带 sort：上游按 full_name 排序时只按仓名分组，同名仓（多家 owner 下都有
    # `grape`）横跨 per_page 边界时相邻两页给同一条、漏掉组内另一条，且响应头的
    # total_count 仍报全集数 → 漏掉的仓永远建不出 user_repos 行。
    while True:
        url = f"{API_BASE}/user/repos?type=all&per_page=100&page={page}"
        data, resp_headers = _req("GET", url, api_token, with_headers=True)
        log.info(f"fetch_repos page {page}: type={type(data).__name__}, len={len(data) if isinstance(data, (list, dict)) else '?'}")
        if not data:
            break
        items = _project_items(data)
        if page == 1:
            expected = _header_int(resp_headers, "total_count")
        _absorb(items)
        if len(items) < 100:
            break
        page += 1

    if expected and len(repos) < expected:
        log.warning(f"fetch_repos 条数少于 total_count={expected} unique={len(repos)} "
                    f"(current_user={current_user})，换 per_page=50 复核补齐")
        page = 1
        while len(repos) < expected:
            url = f"{API_BASE}/user/repos?type=all&per_page=50&page={page}"
            data = _req("GET", url, api_token)
            items = _project_items(data)
            if not items:
                break
            _absorb(items)
            if len(items) < 50:
                break
            page += 1
        if len(repos) < expected:
            log.error(f"fetch_repos 复核后仍缺条 total_count={expected} unique={len(repos)} "
                      f"(current_user={current_user})")
    elif expected and len(repos) > expected:
        # 只可能是上游 total_count 报小了；这里不去补拉，留在日志里供对账。
        log.info(f"fetch_repos 去重后条数多于 total_count={expected} unique={len(repos)} "
                 f"(current_user={current_user})，按上游实际返回为准")

    max_orgs = _org_backfill_max_orgs()
    max_pages = _org_backfill_max_pages()
    deadline = _org_backfill_deadline()
    try:
        orgs = fetch_user_orgs(api_token, login=current_user, limit=max_orgs)
    except Exception as e:
        log.warning(f"fetch_repos org backfill skipped: {type(e).__name__}: {e}")
        orgs = []
        _mark_degraded("org_discovery_error")
    if not isinstance(orgs, list):
        orgs = []
        _mark_degraded("orgs_not_list")
    deadline_hit = False
    deadline_org = ""
    for org in orgs[:max_orgs]:
        if deadline is not None and time.monotonic() - stage_started >= deadline:
            deadline_hit = True
            break
        if not isinstance(org, dict):
            continue
        org_login = str(org.get("login") or "").strip()
        if not org_login:
            continue
        fetched = 0
        reported_total = 0
        page_limit_hit = False
        for org_page in range(1, max_pages + 1):
            if deadline is not None and time.monotonic() - stage_started >= deadline:
                deadline_hit = True
                deadline_org = org_login
                break
            try:
                org_resp = fetch_org_repos(api_token, org_login, page=org_page, per_page=100)
            except Exception as e:
                log.warning(f"fetch_repos org backfill skipped org={org_login} page={org_page}: "
                            f"{type(e).__name__}: {e}")
                _mark_degraded(f"org_error:{org_login}")
                break
            org_items = (org_resp or {}).get("items") or []
            try:
                org_total = int((org_resp or {}).get("total") or 0)
            except (TypeError, ValueError):
                org_total = 0
            if org_total > reported_total:
                reported_total = org_total
            _absorb(org_items, filter_no_pull=True)
            fetched += len(org_items)
            if reported_total and fetched >= reported_total:
                break
            if not org_items:
                break
            if len(org_items) < 100 and not reported_total:
                break
        else:
            page_limit_hit = True
        if deadline_hit:
            break
        if page_limit_hit:
            log.warning(f"fetch_repos org backfill page limit reached org={org_login} "
                        f"pages={max_pages} fetched={fetched} reported_total={reported_total} "
                        f"truncated=true")
            _mark_degraded(f"page_limit:{org_login}")
        elif reported_total and fetched < reported_total:
            log.warning(f"fetch_repos org backfill incomplete org={org_login} "
                        f"fetched={fetched} reported_total={reported_total} truncated=true")
            _mark_degraded(f"incomplete:{org_login}")
    if deadline_hit:
        log.warning(f"fetch_repos org backfill deadline reached after {deadline:.1f}s "
                    f"org={deadline_org or '-'} truncated=true (current_user={current_user})")
        _mark_degraded("deadline")

    log.info(f"fetch_repos total: {len(repos)} repos (current_user={current_user})")
    if with_status:
        return repos, status
    return repos


def _header_int(headers, name: str) -> int:
    """响应头取整数值（大小写不敏感），缺失或非数字回 0。"""
    for key, value in (headers or {}).items():
        if str(key).lower() == name.lower():
            try:
                return int(str(value).strip())
            except ValueError:
                return 0
    return 0

def _project_items(payload) -> list:
    """GitCode 列表响应 → 项目行列表（容忍裸数组 / {data|list|items|content} 包装）。

    与 `fetch_repos_with_role` 同口径：上游同族端点在不同版本上给过
    `[...]` / `{"data": [...]}` / `{"list": [...]}` 三种形态，调用方不该各自猜。
    """
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "list", "items", "content"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def fetch_org_repos(api_token: str, owner: str, page: int = 1,
                    per_page: int = 100) -> dict:
    """GitCode 组织仓库单页拉取（Issue #5231）。

    `GET /api/v5/orgs/{owner}/repos?page=&per_page=` —— 组织命名空间下的仓库清单
    （含私有仓；可见性由 token 权限决定）。返回：

    ``{"items": [...], "page": int, "per_page": int, "total": int}``

    ``total`` 优先取响应体里的总数，取不到回 0（调用方按「短页即止」收敛）。
    上游 4xx 抛 ``UpstreamAPIError``（携带真实状态码），网络失败抛
    ``RuntimeError("Cannot reach GitCode API: ...")`` —— 归类成结构化原因由上层做，
    这里绝不折成空列表（空列表必须区分「真的没有」与「没拉到」）。
    """
    if not api_token:
        raise RuntimeError("GitCode API Token 未配置")
    name = str(owner or "").strip()
    if not name:
        raise ValueError("owner is required")
    page = max(1, int(page or 1))
    per_page = max(1, min(int(per_page or 100), 100))
    url = (f"{API_BASE}/orgs/{urllib.parse.quote(name, safe='')}/repos"
           f"?page={page}&per_page={per_page}")
    payload = _req("GET", url, api_token)
    items = _project_items(payload)
    total = 0
    if isinstance(payload, dict):
        for key in ("total", "total_count", "total_num"):
            try:
                total = int(payload.get(key) or 0)
            except (TypeError, ValueError):
                total = 0
            if total:
                break
    return {"items": items, "page": page, "per_page": per_page, "total": total}


def get_user_gitcode_login_status(api_token: str) -> tuple[str, int]:
    """Issue #3563: (login, status) 变体——透出上游状态码，不抛契约不变。

    status 口径：0=成功；>=400=上游 HTTP 状态码（401/403/5xx）；
    -1=网络/未知失败。成功/失败各有独立日志行（provider、status、结果）。
    """
    if not api_token:
        return "", -1
    try:
        data = _req("GET", f"{API_BASE}/user", api_token)
        login = data.get("login", "") or ""
        log.info(f"get_user_gitcode_login: ok (login={login})")
        return login, 0
    except UpstreamAPIError as e:
        log.warning(f"get_user_gitcode_login failed (status={e.status_code}): {e.message[:120]}")
        return "", e.status_code
    except RuntimeError as e:
        log.warning(f"get_user_gitcode_login failed: {e}")
        return "", -1

def get_user_gitcode_login(api_token: str) -> str:
    """获取当前 token 的 GitCode 登录用户名（GET /api/v5/user）。

    Issue #3563：变薄包装——失败返回空串的既有契约不变（20+ 调用点零改动）；
    需要上游状态码的调用方改用 get_user_gitcode_login_status。
    """
    login, _status = get_user_gitcode_login_status(api_token)
    return login

def fetch_user_orgs(api_token: str, *, admin_only: bool = False,
                    login: str = "", limit: int = 0) -> list[dict]:
    """获取当前 token 用户的 GitCode 组织列表。

    Issue #543：迁移目标组织下拉框数据源。
    返回 [{"login", "name", "avatar_url"}, ...]（login 为组织账号名，用作 target_owner）。
    失败抛 RuntimeError（由 with_oauth_token 统一处理 401/403 token 失效）。

    GitCode 无 /user/orgs 端点（404），需先获取用户 login，
    再走 /users/{login}/orgs 查组织列表。
    admin_only=True 时改走 /users/orgs?admin=true（仅返回当前用户可管理的组织，
    用于「创建组织仓库」的所有者下拉，避免列出无建仓权限的空间）。
    login 非空时直接复用已取到的当前用户 login，不再请求 /user；
    limit>0 时取满 limit 个组织即停止翻页并记 warning。
    """
    if not api_token:
        raise RuntimeError("GitCode API Token 未配置")

    # 1. 获取当前用户 login
    login = str(login or "").strip()
    if not login:
        user_url = f"{API_BASE}/user"
        user_data = _req("GET", user_url, api_token)
        login = user_data.get("login") or user_data.get("username") or ""
    if not login:
        raise RuntimeError("无法获取当前用户 login")

    # 2. 查用户组织列表
    orgs: list[dict] = []
    page = 1
    while True:
        if admin_only:
            url = f"{API_BASE}/users/orgs?per_page=50&page={page}&admin=true"
        else:
            url = f"{API_BASE}/users/{urllib.parse.quote(login, safe='')}/orgs?per_page=50&page={page}"
        data = _req("GET", url, api_token)
        items = data if isinstance(data, list) else []
        if not items and isinstance(data, dict):
            for key in ("data", "list", "items", "content"):
                if key in data and isinstance(data[key], list):
                    items = data[key]
                    break
        for o in items:
            if not isinstance(o, dict):
                continue
            org_login = o.get("login") or o.get("path") or o.get("username") or ""
            if not org_login:
                continue
            orgs.append({
                "login": org_login,
                "name": o.get("name") or o.get("nickname") or org_login,
                "avatar_url": o.get("avatar_url") or "",
            })
        if limit and len(orgs) >= limit:
            if len(orgs) > limit or len(items) >= 50:
                log.warning(f"fetch_user_orgs truncated at limit={limit} (page={page})")
            orgs = orgs[:limit]
            break
        if len(items) < 50:
            break
        page += 1
        if page > 20:  # 安全上限（1000 组织）
            break
    return orgs


def fetch_github_orgs(api_token: str, *, admin_only: bool = False) -> list[dict]:
    """获取当前 token 用户可建仓的 GitHub 组织（创建组织仓库的所有者下拉）。

    优先 /user/memberships/orgs（带 role；admin_only 时只保留 role=admin，
    即拥有组织级建仓/管理权限的组织），该端点 404/权限不足时回落到 /user/orgs。
    返回 [{"login", "name", "avatar_url"}, ...]。
    """
    if not api_token:
        raise RuntimeError("GitHub API Token 未配置")

    orgs: list[dict] = []
    memberships_ok = False
    page = 1
    try:
        while True:
            url = (f"{_GITHUB_API_BASE}/user/memberships/orgs"
                   f"?state=active&per_page=100&page={page}")
            data = _github_req("GET", url, api_token)
            items = data if isinstance(data, list) else []
            if not items:
                break
            memberships_ok = True
            for m in items:
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or "").lower()
                if admin_only and role and role != "admin":
                    continue
                org = m.get("organization") if isinstance(m.get("organization"), dict) else m
                login = org.get("login") or ""
                if not login:
                    continue
                orgs.append({
                    "login": login,
                    "name": org.get("name") or login,
                    "avatar_url": org.get("avatar_url") or "",
                })
            if len(items) < 100:
                break
            page += 1
            if page > 10:  # 安全上限（1000 组织）
                break
    except Exception as exc:
        # memberships 端点依赖 read:org 等 scope；失败时回落 /user/orgs（若 token 本身
        # 无效，回落也会失败并上抛，由路由层标记 connected=false）。
        log.warning(f"fetch_github_orgs memberships fallback: {exc}")
        memberships_ok = False
        orgs = []

    if memberships_ok:
        return orgs

    # 回落：/user/orgs（无 role 字段，只能按成员关系列出）
    page = 1
    while True:
        url = f"{_GITHUB_API_BASE}/user/orgs?per_page=100&page={page}"
        items = _github_req("GET", url, api_token)
        if not isinstance(items, list) or not items:
            break
        for o in items:
            if not isinstance(o, dict):
                continue
            login = o.get("login") or ""
            if not login:
                continue
            orgs.append({
                "login": login,
                "name": o.get("name") or login,
                "avatar_url": o.get("avatar_url") or "",
            })
        if len(items) < 100:
            break
        page += 1
        if page > 10:
            break
    return orgs


# 支持「在组织空间创建仓库」的平台 → 组织列表抓取实现。
# 逐行单平台键：平台能力表驱动，新增平台只需在此登记，路由层零平台分支。
_ORG_NAMESPACE_FETCHERS = {
    "gitcode": fetch_user_orgs,
    "github": fetch_github_orgs,
}


def org_namespace_providers() -> list[str]:
    """支持选择所属空间（个人/组织）的 provider 列表。"""
    return sorted(_ORG_NAMESPACE_FETCHERS)


def fetch_org_namespaces(provider: str, api_token: str) -> list[dict]:
    """按 provider 抓取当前用户可创建仓库的组织空间列表（未登记平台返回 []）。"""
    fetcher = _ORG_NAMESPACE_FETCHERS.get(str(provider or "").lower())
    if fetcher is None:
        return []
    return fetcher(api_token, admin_only=True)


def create_repo(api_token: str, name: str, description: str = "", private: bool = False,
                owner: str = "", path: str = "", auto_init: bool = False,
                default_branch: str = "main") -> dict:
    """创建空仓库（POST /api/v5/user/repos，指定 owner 时 POST /api/v5/orgs/{owner}/repos）。

    owner 为空 = 在 token 用户个人空间创建；owner 为组织 path 时在组织空间创建。
    path/GitCode 仓库 URL 路径，缺省与 name 一致。
    返回 GitCode 仓库信息（含 full_name / html_url 等）。同名仓库冲突时抛 RuntimeError。
    """
    if not api_token:
        raise RuntimeError("GitCode API Token 未配置")
    if not name:
        raise RuntimeError("仓库名不能为空")
    owner = (owner or "").strip()
    repo_path = (path or "").strip() or name
    body = {
        "name": name,
        "description": description,
        "private": bool(private),
        "auto_init": bool(auto_init),
        "default_branch": (default_branch or "main"),
        "repository_type": "code",
        "path": repo_path,
    }
    endpoint = (f"{API_BASE}/orgs/{urllib.parse.quote(owner, safe='')}/repos"
                if owner else f"{API_BASE}/user/repos")
    result = _req("POST", endpoint, api_token, body)
    full_name = result.get("full_name", "")
    if not full_name and result.get("name"):
        if owner:
            full_name = f"{owner}/{result.get('name')}"
        else:
            full_name = f"{get_user_gitcode_login(api_token)}/{result.get('name')}"
    if not full_name:
        raise RuntimeError(f"创建仓库成功但未返回仓库信息: {json.dumps(result, ensure_ascii=False)[:200]}")
    return result

def set_default_branch(api_token: str, owner: str, repo: str, branch: str,
                       provider: str = "gitcode") -> bool:
    """把已存在分支设为仓库默认分支（组织仓库默认 main / 存量分支收口）。

    GitHub/GitCode 建仓时对自定义 default_branch 支持不一致；统一在建出首个分支后
    通过平台 API 校正。失败只返回 False，由调用方 best-effort 记录。
    """
    branch = (branch or "").strip()
    if not (api_token and owner and repo and branch):
        return False
    prov = (provider or "gitcode").strip().lower()
    from src.domains.mgmt.vcs import resolve_provider
    adapter = resolve_provider(prov)
    if adapter is None:
        # 未知/未装卡平台 fail-closed：不得落 GitCode 兜底把该平台 token 发往 /api/v5。
        log.warning(f"set default branch skipped provider={prov} {owner}/{repo} -> {branch}: "
                    "no platform card/adapter")
        return False
    try:
        return bool(adapter.set_default_branch(api_token, owner, repo, branch))
    except Exception as exc:
        log.warning(f"set default branch failed provider={prov} {owner}/{repo} -> {branch}: {exc}")
    return False


def _set_default_branch_github(api_token: str, owner: str, repo: str,
                               branch: str) -> bool:
    _github_req("PATCH", f"{_GITHUB_API_BASE}/repos/{owner}/{repo}",
                api_token, {"default_branch": branch})
    return True


def _set_default_branch_gitcode(api_token: str, owner: str, repo: str,
                                branch: str) -> bool:
    _req("PATCH", f"{API_BASE}/repos/{urllib.parse.quote(owner, safe='')}/"
                  f"{urllib.parse.quote(repo, safe='')}",
         api_token, {"default_branch": branch})
    return True


def delete_gitcode_repo(api_token: str, owner: str, repo: str) -> bool:
    """删除 GitCode 仓库（DELETE /api/v5/repos/{owner}/{repo}）。

    Issue #2261：删除组织时回收该组织自动创建的仓库。仅允许对「组织自动仓库」
    调用；用户手工关联的仓库绝不能走这里（删组织不应删用户的远端仓库）。
    """
    if not (api_token and owner and repo):
        raise RuntimeError("delete repo: token/owner/repo 不能为空")
    _req("DELETE", f"{API_BASE}/repos/{owner}/{repo}", api_token)
    return True


def delete_github_repo(api_token: str, owner: str, repo: str) -> bool:
    """删除 GitHub 仓库（DELETE /repos/{owner}/{repo}）。语义同 delete_gitcode_repo。"""
    if not (api_token and owner and repo):
        raise RuntimeError("delete repo: token/owner/repo 不能为空")
    _github_req("DELETE", f"https://api.github.com/repos/{owner}/{repo}", api_token)
    return True


# 仓库删除能力注册表：一个平台一行，避免调用方写 `if provider == ...` 分叉。
# 值存函数名而非函数对象：测试/装配层 monkeypatch 同名函数时仍能生效。
_REPO_DELETE_IMPL = {}
_REPO_DELETE_IMPL["gitcode"] = "delete_gitcode_repo"
_REPO_DELETE_IMPL["github"] = "delete_github_repo"


def delete_repo_for_provider(provider: str, api_token: str,
                             owner: str, repo: str) -> bool:
    """按 provider 派发仓库删除；未登记平台抛错（调用方决定是否降级）。"""
    name = _REPO_DELETE_IMPL.get(str(provider or "").strip().lower())
    fn = globals().get(name) if name else None
    if fn is None:
        raise RuntimeError(f"provider {provider!r} 暂不支持删除仓库")
    return fn(api_token, owner, repo)


def _run_git(args: list[str], cwd: str, timeout: int = 120) -> str:
    """在指定目录执行 git 命令，返回 stdout。失败抛 RuntimeError。"""
    import subprocess
    try:
        # 与预检探针共用同一份 env 构造（_git_env）：探针能读 = 真实下载能读。
        _env = _git_env()
        p = subprocess.run(
            ["git", "-c", "credential.helper="] + args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_env,
        )
    except FileNotFoundError:
        raise RuntimeError("服务器未安装 git CLI")
    except subprocess.TimeoutExpired:
        raise RuntimeError("git 操作超时")
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip()[:500]
        raise RuntimeError(f"git {' '.join(args[:2])} 失败: {err}")
    return (p.stdout or "").strip()

def _download_and_extract_tarball(url, workdir, tmp, headers=None, token=None):
    """下载 tarball 并解压到 workdir，然后 git init（统一用于 GitHub/GitCode）。"""
    import tarfile
    if token and not headers:
        headers = {"PRIVATE-TOKEN": token}
    resp = _requests.get(url, headers=headers or {}, timeout=60, stream=True, allow_redirects=True)
    if resp.status_code != 200:
        raise RuntimeError(f"tarball 下载失败: HTTP {resp.status_code}")
    tarball_path = os.path.join(tmp, "source.tar.gz")
    with open(tarball_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=8192):
            f.write(chunk)
    os.makedirs(workdir, exist_ok=True)
    with tarfile.open(tarball_path, "r:gz") as tar:
        members = tar.getmembers()
        if not members:
            raise RuntimeError("tarball 为空")
        for m in members:
            # 去掉第一层目录（owner-repo-hash/ 或 repo-branch/）
            parts = m.name.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                continue
            m.name = parts[1]
            try:
                tar.extract(m, workdir)
            except Exception:
                pass
    _run_git(["init"], workdir)

def _download_gitcode_tarball(source_repo, workdir, tmp, token):
    """GitCode 不支持 tarball API，回退到 shallow clone + 删除 .git（避免 shallow push 问题）。

    2026-11-22：地址与鉴权方式都改走 runtime 契约——旧实现把
    `https://oauth2:{token}@gitcode.com/...` 写死平台，且把 token 拼进 URL
    （进程列表/日志/错误信息泄漏面）。现在：地址=clone_params(clone_url)，
    凭据=clone_auth_header → `git -c http.extraheader=` 注入。
    """
    if not token:
        raise RuntimeError("GitCode 模板需要 Bot token 拉取")
    from src.domains.runtime import public as _runtime_public

    url = _runtime_public.clone_url(source_repo)
    header = _runtime_public.clone_auth_header(source_repo, token)
    _run_git(["-c", f"http.extraheader=Authorization: {header}",
              "clone", "--quiet", "--depth", "1", url, workdir], tmp)
    shutil.rmtree(os.path.join(workdir, ".git"), ignore_errors=True)
    _run_git(["init"], workdir)

def push_template_to_repo(template: dict, owner_login: str, target_repo: str,
                          user_token: str, bot_token: str = "", provider: str = "gitcode",
                          user_id: str = "") -> bool:
    """将模板内容推送到新仓库。

    template: 配置中的模板对象（含 source / source_repo / id）
    target_repo: 目标仓库名（不含 owner）
    provider：目标平台（push 目标 URL 从平台卡派生）
    来源:
      - source="local" → 复制 examples/{template_id}/（或旧路径 configs/project-templates/{id} 兜底）到临时目录
      - source="git"   → git clone source_repo（用 bot_token 拉取）
    目标: 设置 remote 为个人新仓库并 git push -u origin HEAD:main。成功返回 True。
    """
    import os
    import shutil
    import tempfile
    from src.kernel.config import EXAMPLE_DIR, CONFIG_DIR

    if not user_token or not owner_login or not target_repo:
        raise RuntimeError("缺少用户 token 或目标仓库信息")
    if not template:
        raise RuntimeError("模板配置缺失")

    source = template.get("source", "git")
    # D105-17：目标平台卡 fail-closed 前置——未知/未配卡平台在拉取模板源之前
    # 即显式报错（不再事后才在 push 阶段暴露）
    from src.domains.runtime.public import get_platform_card
    _tgt_card = get_platform_card(provider)
    if _tgt_card is None:
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：未配置平台卡，无法派生模板 push 目标。"
            f"请在平台卡（src/vcs/platform_card）中配置该平台（含 host）后重试"
        )
    _tgt_host = _tgt_card.host
    tmp = tempfile.mkdtemp(prefix="ptmpl_")
    try:
        if source == "local":
            template_id = template.get("id", "")
            src_dir = os.path.join(EXAMPLE_DIR, template_id)
            if not os.path.isdir(src_dir):
                # 旧路径兜底（兼容历史部署/自建镜像）
                src_dir = os.path.join(CONFIG_DIR, "project-templates", template_id)
            if not os.path.isdir(src_dir):
                raise RuntimeError(f"本地模板目录不存在: {src_dir}")
            workdir = os.path.join(tmp, "repo")
            shutil.copytree(src_dir, workdir)
            if not os.path.isdir(os.path.join(workdir, ".git")):
                _run_git(["init"], workdir)
        else:
            source_repo = template.get("source_repo", "")
            clone_url = template.get("clone_url", "")
            # 2026-11-27：源平台缺失不再默认 gitcode（那会把目标平台凭据拿去拉源平台仓，
            # 跨平台必 403 → 用户只见 502）。统一走 resolve（显式优先，缺失则探测源仓所在平台）。
            source_platform = resolve_template_source_platform(template, provider)
            from src.domains.runtime.public import list_vcs_platforms
            if source_platform not in set(list_vcs_platforms()):
                raise ValueError(
                    f"模板源平台 '{source_platform}' 未支持（允许 gitcode/github）；"
                    "请在平台卡配置该平台或改用受支持的模板源")
            if not source_repo and not clone_url:
                raise RuntimeError("git 模板缺少 source_repo / clone_url 配置")
            workdir = os.path.join(tmp, "repo")
            # 凭据按「源平台」取（2026-11-27 修）：此前用目标平台的 bot token 拉源平台，
            # 跨平台必 403（GitCode 回「project could not be found」），最终折成 502。
            from src.domains.mgmt.user.db import get_global_bot_token_for
            _src_token = get_global_bot_token_for(source_platform) or ""
            if not _src_token:
                if source_platform == provider:
                    # 同平台：目标平台 token 就是源平台 token，可安全复用
                    _src_token = bot_token or user_token
                else:
                    raise TemplateSourceUnavailable(
                        f"模板源平台 '{source_platform}' 缺少可用凭据（全局 bot token），"
                        f"无法拉取源仓 {source_repo or clone_url}；请配置该平台 bot token 后重试")
            # S90/D66：源平台分派表（github 源 gh tarball / gitcode shallow-clone）；
            # 表外平台按平台卡 download_base 派生通用归档下载器——卡未声明
            # download_base 时显式报错（不再静默回落 gitcode 下载器拉错平台）。
            # PR #2502 审查 O3：**解析与执行分两步**。解析失败是配置错误（平台卡缺
            # download_base / 平台未注册），必须原样抛出，不能折成「模板源仓不可用（已下线
            # 或无权访问）」——否则排障会把配置问题当成源仓下线（同 #3482 系列教训：
            # 错误语义折叠比报错更贵）。执行期异常才折成可读的源仓不可用，且保留原始异常类名。
            _src_downloader = _template_source_downloader(source_platform)
            try:
                _src_downloader(
                    source_repo or clone_url, workdir, tmp, _src_token)
            except TemplateSourceUnavailable:
                raise
            except Exception as _src_err:
                # 源仓下线/私有/无权访问在这里统一转成可读错误，避免上游 404 原文
                # 被折成「仓库已创建但模板代码写入失败」的 502。
                raise TemplateSourceUnavailable(
                    f"模板源仓不可用（已下线或无权访问）: {source_repo or clone_url} "
                    f"— {type(_src_err).__name__}: {str(_src_err)[:200]}") from _src_err

        # D105-17：目标 host 已从平台卡派生（见函数头部 fail-closed 前置校验）
        # D105-18: .github/workflows handling follows the credential capability (three states):
        # True = declared capable (keep); False = declared restricted (delete); None = **keep**
        # Owner decision A (2026-11-25, #4301): the unknown case no longer falls
        # back to the platform-card default (github card = false -> delete).
        # Silent file loss was worse than an explicit failure; if the kept
        # directory is actually refused, the push error below is translated into
        # an actionable hint. #3386 kept this deletion behind a TODO whose exit
        # conditions are now satisfied by #3386 (scope probe / bind warning) plus
        # this change (task precheck, template keep), so the fallback is retired.
        _wf = (credential_workflows_write(user_id, provider)
               if user_id else None)
        _wf_denied = _wf is False
        if _wf is None:
            log.info("push_template_to_repo: credential workflows capability unknown; "
                     "keeping .github/workflows (owner decision A, 2026-11-25)")
        # push 目标 URL：任何分支都必须携带真实 token。
        # 历史 bug：受限分支（_wf_denied）曾拼 `https://***@host/...` —— 字面量
        # "***" 当用户名、没有密码，子进程里没有 credential helper/TTY，
        # git 直接报 `could not read Password for 'https://***@host':
        # No such device or address`，模板代码 100% 写不进去（线上 502：
        # 「仓库已创建但模板代码写入失败」）。
        # 删 .github/workflows 的目的正是「用受限 token 也能推上去」，所以
        # token 必须照常携带。
        target_url = f"https://oauth2:{user_token}@{_tgt_host}/{owner_login}/{target_repo}.git"
        if _wf_denied:
            # Credential EXPLICITLY declares no workflow write capability -> the
            # push of .github/workflows would be refused, so drop the directory
            # (deletion now follows the credential declaration, not a platform
            # name or card default).
            _wf_dir = os.path.join(workdir, ".github", "workflows")
            if os.path.isdir(_wf_dir):
                shutil.rmtree(_wf_dir, ignore_errors=True)
                log.info("Removed .github/workflows from template "
                         "(credential declares workflows_write=False)")
        if _run_git_has_origin(workdir):
            _run_git(["remote", "remove", "origin"], workdir)
        _run_git(["remote", "add", "origin", target_url], workdir)
        # D17 扫雷四轮：提交身份 email 的 host 从目标 URL 派生（跨平台正确，
        # github 仓库不再盖 gitcode 邮戳）
        _bot_host = _host_of_url(target_url)
        if not _bot_host:  # D105-17 fail-closed：host 解析失败不再伪装 gitcode
            # 不回显完整 URL（含 clone 凭据）
            raise RuntimeError("无法从模板 push 目标 URL 解析 host（fail-closed）")
        _run_git(["config", "user.email", f"devops-bot@{_bot_host}"], workdir)
        _run_git(["config", "user.name", "DevOps Bot"], workdir)
        _run_git(["add", "-A"], workdir)
        if _git_has_changes(workdir):
            _run_git(["commit", "-m", "Init from project template"], workdir)
        _run_git(["branch", "-M", "main"], workdir)
        # D43: push 统一走 _run_git（可被测试 mock），超时 180s。
        # 来源（2026-11-23 实测）：主控 → gitlab.com 小仓（95KB）clone 2.48s、
        # push 2.16s；按同量级带宽外推 180s 可覆盖约数百 MB 模板仓，约为实测的
        # 80 倍余量，同时小于 CI 侧 10 分钟作业上限。
        # 2026-11-22（B + A 双层）：
        #   B：先走**普通 push**（空仓库/可快进 → 直接落在 main，不再覆盖平台初始提交）
        #   A：普通 push 不行（远端已有提交）才 --force；若平台拒绝受保护分支
        #      强推，则退到一次性特性分支，绝不中断建仓。
        pushed_to = "main"
        try:
            try:
                _run_git(["push", "-u", "origin", "HEAD:main"], workdir, timeout=180)
            except RuntimeError as _e1:
                if _is_protected_branch_error(str(_e1)):
                    pushed_to = _push_init_branch(workdir)
                else:
                    try:
                        _run_git(["push", "--force", "-u", "origin", "HEAD:main"],
                                 workdir, timeout=180)
                    except RuntimeError as _e2:
                        if not _is_protected_branch_error(str(_e2)):
                            raise
                        pushed_to = _push_init_branch(workdir)
        except RuntimeError as _e:
            # Template keeps .github/workflows on the unknown capability case, so a
            # real refusal must be explained and self-fixable instead of surfacing
            # the raw platform message to the repository-creation caller.
            if not _is_workflow_scope_error(str(_e)):
                raise
            raise RuntimeError(_workflow_scope_hint(str(_e))) from _e
        if pushed_to != "main":
            log.warning(
                f"push_template_to_repo: 默认分支受保护（{provider}，{owner_login}/{target_repo}），"
                f"模板代码已改推分支 '{pushed_to}'；请由人工/流水线合入默认分支")
        # 返回落点：调用方据此区分「模板已在 main」与「模板只在 feat 分支、main 为空」
        return {"ok": True, "pushed_to": pushed_to}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def _is_protected_branch_error(msg: str) -> bool:
    """平台拒绝「向受保护默认分支强推」的错误文本判定（GitLab/GitHub/Gitee 口径）。

    只认受保护分支的**专有**文案：`pre-receive hook declined` 是 GitLab 所有 hook
    拒绝（密钥扫描/提交策略/自定义规则）的通用后缀，单凭它会把手滑的拒绝也当成
    「受保护分支」→ 静默退到一次性分支并吞掉真实错误。
    """
    return any(k in (msg or "") for k in (
        "protected branch", "protected_branch",
        "not allowed to force push",
        "You are not allowed to push code to protected"))


def _is_workflow_scope_error(msg: str) -> bool:
    """Detect the platform refusal caused by a credential without workflow scope (#4301)."""
    m = (msg or "").lower()
    if ("without `workflow` scope" in m
            or "without 'workflow' scope" in m
            or "without workflow scope" in m):
        return True
    # Fallback for reworded platform copy (review I-7): still anchored on "workflow" so an
    # unrelated hook decline (pre-receive/secret scan) is never relabelled as this failure.
    return "workflow" in m and ("push declined" in m or "422" in m)


def _workflow_scope_hint(msg: str) -> str:
    """Turn the workflow-scope refusal into an actionable error (owner decision A)."""
    first = next((l.strip() for l in (msg or "").splitlines() if l.strip()), "")
    return ("模板含 .github/workflows，但推送凭据没有 workflow 写权限，平台拒绝了推送"
            + (f"：{first}" if first else "") + "。"
            "请为推送账号补上该权限后重试：经典 PAT 勾选 workflow；细粒度 PAT 把 "
            "Workflows 设为 Read and write；或改用有该权限的仓库 Bot；"
            "走 GitHub 登录授权推送的，需登录渠道含 workflow 并重新授权一次。")


def _push_init_branch(workdir: str) -> str:
    """受保护分支兜底：把模板代码推到一次性特性分支，返回分支名（A 方案）。"""
    import time as _time
    branch = f"feat/init-from-template-{_time.strftime('%Y%m%d%H%M%S')}"
    _run_git(["push", "-u", "origin", f"HEAD:{branch}"], workdir, timeout=180)
    return branch


def _run_git_has_origin(workdir: str) -> bool:
    try:
        out = _run_git(["remote"], workdir)
        return bool(out.strip())
    except RuntimeError:
        return False

def _git_has_changes(workdir: str) -> bool:
    try:
        out = _run_git(["status", "--porcelain"], workdir)
        return bool(out.strip())
    except RuntimeError:
        return True

# Issue #7632 CS2-05：三态契约与异常类统一由 `src.kernel.hook_lookup` 定义，
# 这里保留同名导出（既有 `from ...repo_manager import WebhookLookupUncertain` 不变）。
# 原类文档把「空列表」列为无法判定，与实际三态（空列表=确认无）相反，已在共享定义纠正。


def find_existing_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                          _retries: int = 3, api_base: str = API_BASE) -> int | None:
    """检查仓库是否已有指向 webhook_url 的 webhook，有则返回 webhook_id（429/5xx 退避重试）。

    三态契约：返回 id = 命中；返回 None = 读到完整 hooks 列表且无匹配（确认不存在，
    空列表同样代表该仓尚无 hook，是首次托管的常态）；非列表响应、权限/网络错误与
    重试耗尽抛 ``WebhookLookupUncertain``（无法判定）。权限不足由上游以 401/403
    状态码拒绝并在此抛出，不会被折成空列表——因此空列表才是「确认无匹配」。
    D105-19：api_base 从平台卡派生（gitee_v5 方言家族通用），默认 gitcode.com。
    """
    if not webhook_url:
        raise WebhookLookupUncertain("find_existing_webhook: webhook_url missing")
    import time
    from src.kernel.config import log as _log
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    _last_err: Exception | None = None
    for i in range(_retries):
        try:
            hooks = _req("GET", url, api_token)
        except RuntimeError as e:
            _last_err = e
            code = _extract_http_code(e) or 0
            if code in _RETRYABLE_CODES or "too large" in str(e) or "429" in str(e):
                time.sleep(2 ** i)
                continue
            raise
        _found = pick_hook_id(hooks, lambda h: h.get("url") == webhook_url,
                              label="find_existing_webhook", owner=owner, repo=repo)
        if _found is None and not hooks:
            # 空列表 = 该仓尚无 hook（权限不足会以状态码抛在上方，不折成空列表），
            # 是首次托管/删净后重托管的常态，按确认无匹配处理。
            _log.info(f"find_existing_webhook: no hooks for {owner}/{repo}")
        return _found
    raise WebhookLookupUncertain(
        f"find_existing_webhook: retries exhausted for {owner}/{repo}") from _last_err


def get_webhook_password(api_token: str, owner: str, repo: str, hook_id: int,
                         api_base: str = API_BASE) -> "str | None":
    """回读上游 hook 的 password（GitCode/Gitee v5 会明文回显）。

    返回字符串（含空串表示 hook 未在列表/无 password）；API 不可用返回 None
    表示「未校验上游」，调用方不得把他当成一致。
    """
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    try:
        hooks = _req("GET", url, api_token)
    except Exception as e:  # noqa: BLE001 - 读失败 = 不可判定
        from src.kernel.config import log as _log
        _log.warning(f"get_webhook_password failed for {owner}/{repo}#{hook_id}: "
                     f"{type(e).__name__}: {e}")
        return None
    for h in hooks or []:
        try:
            if int((h or {}).get("id") or 0) == int(hook_id or 0):
                return str((h or {}).get("password") or "")
        except (TypeError, ValueError) as e:
            from src.kernel.config import log as _log
            _log.warning(f"get_webhook_password: malformed hook entry for "
                         f"{owner}/{repo}#{hook_id}: {type(e).__name__}: {e}")
            continue
    return ""


def setup_webhook(api_token: str, owner: str, repo: str, webhook_url: str, webhook_password: str = "",
                  _retries: int = 3, api_base: str = API_BASE) -> int:
    """在指定仓库上创建 DevOps Bot webhook，返回 webhook_id（429/5xx 退避重试）。

    R20.16.2: webhook_password 为空时不再 fallback 到 get_repo_token_with_refresh，
    改为用 api_token（调用方传入的 token）做 password。
    R20.16.1: 调用方应显式传 webhook_password（路径 A 传 bot token，路径 B 传随机密钥）。
    """
    if not webhook_password:
        # 2026-12-19（无灰度）：禁止用访问凭据充当 hook password。调用方必须显式传
        # 仓库级随机密钥；缺失即 fail-closed（宁可不建 hook，也不写出敏感值）。
        raise RuntimeError(
            "setup_webhook: webhook_password 为空（禁止用访问凭据充当 hook password；"
            "调用方须传仓库级随机密钥）")
    import time
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    body = {
        "url": webhook_url,
        "password": webhook_password,
        "push_events": True,
        "issues_events": True,
        "merge_requests_events": True,
        "note_events": True,
        "tag_push_events": True,
        "build_events": True,
        "project_events": True,
        "wiki_events": True,
        "release_events": True,
    }
    last = None
    for i in range(_retries):
        try:
            result = _req("POST", url, api_token, body)
            hook_id = result.get("id", 0)
            if not hook_id:
                raise RuntimeError(f"Created webhook but got no id: {json.dumps(result, ensure_ascii=False)[:200]}")
            return hook_id
        except RuntimeError as e:
            code = _extract_http_code(e) or 0
            if code in _RETRYABLE_CODES or "too large" in str(e) or "429" in str(e):
                log.warning(f"setup_webhook rate-limited (code={code}), retry {i + 1}/{_retries}: {e}")
                last = e
                time.sleep(2 ** i)
                continue
            raise
    raise RuntimeError(f"setup_webhook failed after retries: {last}")

def _get_managed_webhook(repo_key: str) -> int | None:
    """从 managed_repos 表获取 webhook_id（repo_key 带平台前缀）"""
    import sqlite3
    db_path = None
    try:
        from src.kernel.session_manager import db, db_lock
        from src.kernel.repo_key import to_repo_key
        repo_key = to_repo_key(repo_key)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT webhook_id FROM managed_repos WHERE repo_key=?",
                      (repo_key,))
            row = c.fetchone()
            return row[0] if row and row[0] else None
    except:
        return None

def remove_webhook(api_token: str, owner: str, repo: str, webhook_id: int,
                   api_base: str = API_BASE) -> bool:
    """删除指定仓库上的 webhook。"""
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks/{webhook_id}"
    _req("DELETE", url, api_token)
    return True

def get_hosting_provider_config(provider: str) -> dict:
    """返回指定 provider 的托管配置（bot token / bot username / webhook 函数集 / webhook_url 后缀）。

    统一入口，host_repo 和 repair_host 都调此函数，消除散落的 provider 分流逻辑。
    返回 dict:
      - bot_token: 全局 bot token（路径 A 用）
      - bot_username: 全局 bot 用户名
      - find_webhook: 查找已有 webhook 的函数
      - setup_webhook: 创建 webhook 的函数
      - remove_webhook: 删除 webhook 的函数
      - webhook_url_suffix: webhook 路由后缀（"/webhook/github" 或 "/webhook/gitcode"）
      - db_token_field: managed_repos 中存 webhook token 的列名
      - db_bot_token_field: managed_repos 中存 bot token 的列名
    D105-19（平台化到位）：webhook 函数集按平台卡 webhook_dialect 分派
    （github_web→find_existing_github_webhook/setup_github_webhook/remove_github_webhook；
    gitee_v5→find_existing_webhook/setup_webhook/remove_webhook），api_base 从卡派生。
    其余全部从平台卡派生（webhook_url_suffix 走 _webhook_path_from_card，
    db 字段名走卡 token_storage_field/webhook_token_field——内置卡缺省派生式
    与存量列名逐字节一致）。未知/未配卡平台、webhook_dialect 未声明均
    fail-closed ValueError（不再按 gitcode 存量配置静默放行）。
    """
    from src.domains.mgmt.user.db import get_global_bot_token_for
    from src.domains.runtime.public import get_platform_card
    _pc = get_platform_card(provider)
    if _pc is None:
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：未配置平台卡，无法派生托管配置。"
            f"请在平台卡（src/vcs/platform_card）中配置该平台后重试"
        )
    # D105-19（平台化到位，用户拍板）：webhook 三件套按卡 webhook_dialect 分派
    # （github_web=GitHub web-hooks 家族 / gitee_v5=v5 hooks 家族），api_base 从卡
    # 派生（不再硬编码 api.github.com / gitcode.com）；provider=="github" 特例分支
    # 消除——同为 github API 方言的 gitcode/gitee webhook 形态实为 v5，卡声明即分派。
    # 分派走 _WEBHOOK_FUNC_FAMILIES 注册表：新平台要么复用既有家族（卡声明
    # webhook_dialect + 自己的 api_base，零代码），要么注册新家族（表加一行 +
    # platform_card 枚举加一项，消费侧零改动）。函数以 functools.partial 绑定卡
    # api_base，指针签名（token/owner/repo/url）不变。
    import functools
    _wd = getattr(_pc, "webhook_dialect", "") or ""
    _family = _WEBHOOK_FUNC_FAMILIES.get(_wd)
    if _family is None:
        raise ValueError(
            f"平台 '{provider}' webhook 形态未支持（webhook_dialect={_wd!r}）："
            f"请在平台卡声明已实现的 webhook_dialect"
            f"（{'/'.join(_WEBHOOK_FUNC_FAMILIES)}）后再托管"
        )
    _ab = _pc.api_base
    _find_w, _setup_w, _remove_w = (
        functools.partial(_fn, api_base=_ab) for _fn in _family)
    return {
        # Issue #3580 复审：GitLab webhook 的 `token` 只能是共享密钥，绝不能复用
        # PAT/bot token（会随 X-Gitlab-Token 外泄给项目维护者，且 DB 侧密钥为空会
        # 让所有投递 404）。gitlab_v4 家族因此强制走路径 B（随机密钥）：
        # bot_token 置空 → 所有调用点 _use_path_b=True。
        # 单一 bot_token，按用途取用（不再"置空即路径 B"）：
        #   bot_token      —— 全局 bot token：邀请协作者 + 落库回帖凭据 + 路径 A 的 webhook token
        # webhook 鉴权是否走路径 B（用户 token + 随机密钥）由平台卡能力位
        # `webhook_path_b` 决定（gitlab_v4 方言 + 迁移中的 gitcode 在卡构建时已设为
        # True），此处只读，不写 provider/dialect 二元分支（provider 中立门禁 #5993）。
        "bot_token": get_global_bot_token_for(provider),
        "webhook_path_b": bool(getattr(_pc, "webhook_path_b", False)),
        # Issue #5993 能力位透传：gitee_v5 家族（gitcode/gitee）v5 hooks 查询
        # 401/404 需上报可操作 502 详情（卡派生，调用方不写方言分支）。
        "webhook_query_40x_detail": bool(getattr(_pc, "webhook_query_40x_detail", False)),
        # 方言标识：host/repair 的 webhook 鉴权需按方言判定（github_web 恒用
        # 仓库所有者令牌建 hook——GitHub 只允许仓库 admin 管理 webhook）。
        "webhook_dialect": _wd,
        "bot_username": resolve_bot_username(provider),
        "find_webhook": _find_w,
        "setup_webhook": _setup_w,
        "remove_webhook": _remove_w,
        # Issue #5993 能力位：v5 家族（gitee_v5）hooks 列表回显 password——复用已有
        # hook 前先回读比对（卡能力位 webhook_password_echo）；github_web 无此字段，
        # 改用 ping 自愈。方言级校验下沉到 resolve_webhook_reuse，三个托管入口走同
        # 一条路径，避免只有 host_repo 生效。调用方不写方言分支（provider 中立门禁）。
        "read_webhook_password": (
            functools.partial(get_webhook_password, api_base=_ab)
            if bool(getattr(_pc, "webhook_password_echo", False)) else None
        ),
        # Issue #5993 能力位：github_web 家族走 ping 自愈复用校验
        # （卡能力位 webhook_ping_selfheal），不写方言分支。
        "verify_webhook_reuse": (
            (lambda cfg, token, owner, repo, webhook_url, hook_id, secret,
                    repo_key="", actor_user_id="": ensure_github_hook_consistent(
                        cfg, owner, repo, webhook_url, hook_id, secret, token,
                        repo_key=repo_key, actor_user_id=actor_user_id))
            if bool(getattr(_pc, "webhook_ping_selfheal", False)) else None
        ),
        # 卡能力位透传：resolve_webhook_reuse 的兜底校验器装配按能力位判
        # （github_web 家族），调用方不写方言分支。
        "webhook_ping_selfheal": bool(getattr(_pc, "webhook_ping_selfheal", False)),
        # 卡派生回调后缀（卡缺失已被上方 fail-closed 拦截，fallback 恒不触发）
        "webhook_url_suffix": _webhook_path_from_card(provider, f"/webhook/{provider}"),
        # D105-17：db 字段名从卡派生（内置卡缺省=存量列名）。
        # Issue #3580：F4 终态卡显式空串 = 无物理列，凭据只落 rc 单表——
        # 调用方必须传逻辑键 'webhook'/'bot'，不得派生不存在的平台列名。
        "db_token_field": _pc.webhook_token_field or "webhook",
        "db_bot_token_field": _pc.token_storage_field or "bot",
        # B 批（2026-11-13）：建 webhook 的鉴权参数按方言派生——Gitee 系用
        # webhook_password（路径 B=secret / 路径 A=token），GitHub 系用
        # webhook_secret（仅路径 B）。调用方零平台分支。
        "setup_webhook_kwargs": _setup_kwargs_fn(_wd),
    }


def resolve_use_path_b(hcfg: dict, bot_token: str) -> bool:
    """webhook 鉴权是否走路径 B（用户 token + 随机密钥）。

    两个触发条件，缺一不可：
    1. `webhook_path_b`（方言的**安全要求**，如 gitlab_v4：PAT 经 X-Gitlab-Token
       会外泄给项目维护者）；
    2. 没有可用的全局 bot token（路径 A 需要它当 webhook token）。

    历史上调用点各自写 `not bot_token`，于是配上全局 bot token 后 GitLab 会把 PAT
    当 webhook 密钥写进 hook，且 DB 侧密钥为空 → 所有投递 404。三个托管入口
    （host / repair-host / create 内联托管）统一走本函数。
    """
    return bool((hcfg or {}).get("webhook_path_b")) or not (bot_token or "")


def _hook_missing_error(err: Exception) -> bool:
    """上游是否明确回「hook 不存在」（结构化 404）。

    Issue #5374 复审 N2：上游 hook 已被人删掉时，对齐任务每一轮都卡在「删旧」404、
    候选耗尽即 pending，库内 webhook_id 一直 >0 → 同一行永远选中、永不收敛。
    删一个已不存在的 hook 属幂等成功，按厂商行为处理（GitHub DELETE 不存在的 hook
    回 404），允许流程继续走建新。

    Issue #5374 复审 S2：判定只认**结构化**状态码。旧实现在无 `status_code` 时用
    `"404" in 文本` 兜底，上游 5xx/网关报文里出现「404」（响应体、URL、字节数）会被
    误判成「hook 已不存在」，流程照常建新 → 同 URL 挂两条 hook、事件重复投递。
    所有 HTTP 失败都经 `UpstreamAPIError` / `GitLabHookError` 携带 `status_code`，
    因此结构化判定已足够；文本只在调用方日志里做线索。
    """
    return getattr(err, "status_code", None) == 404


def remove_repo_webhook(hcfg: dict | None, token: str, owner: str, repo: str,
                        hook_id: int) -> None:
    """删一条 hook（唯一实现）：404 视为已删除（幂等）；其它错误上抛。"""
    remove = (hcfg or {}).get("remove_webhook")
    if not callable(remove):
        raise RuntimeError("remove_webhook not available for this provider")
    try:
        remove(token, owner, repo, int(hook_id))
        # C2：成功路径也要留调用痕迹（方法/目标，不含令牌值）——删 hook 是破坏性动作
        log.info(f"remove_repo_webhook: deleted hook {owner}/{repo}#{hook_id}")
    except Exception as e:  # noqa: BLE001 - 404 = 已不存在，幂等
        if _hook_missing_error(e):
            log.info(f"remove_repo_webhook: hook {owner}/{repo}#{hook_id} already gone (404)")
            return
        raise


def create_repo_webhook(hcfg: dict | None, token: str, owner: str, repo: str,
                        webhook_url: str) -> dict:
    """建一条 hook（唯一实现，密钥统一走 new_webhook_secret）。

    返回 ``{"hook_id", "secret"}``；失败上抛，调用方决定 loud fail / 试下一个令牌。
    """
    cfg = hcfg or {}
    setup = cfg.get("setup_webhook")
    kwargs_fn = cfg.get("setup_webhook_kwargs")
    if not (callable(setup) and callable(kwargs_fn)):
        raise RuntimeError("setup_webhook not available for this provider")
    secret = new_webhook_secret()
    new_id = setup(token, owner, repo, webhook_url,
                   **kwargs_fn(secret, token, True))
    # 不记 webhook_url 全文（地址里可能带平台侧的一次性标识），只记 hook id 与目标仓
    log.info(f"create_repo_webhook: created hook {owner}/{repo}#{int(new_id or 0)}")
    return {"hook_id": int(new_id or 0), "secret": secret}


def rebuild_repo_webhook(hcfg: dict | None, token: str, owner: str, repo: str,
                         webhook_url: str, *, hook_id: int = 0) -> dict:
    """删旧 → 建新（成对动作的唯一实现）；建新失败时异常上抛，状态由调用方收敛。"""
    if hook_id:
        remove_repo_webhook(hcfg, token, owner, repo, hook_id)
    return create_repo_webhook(hcfg, token, owner, repo, webhook_url)


class HookBuildError(RuntimeError):
    """候选令牌全部失败；``removed`` 表示旧 hook 是否已被删掉（调用方据此清状态）。"""

    def __init__(self, err: Exception, removed: bool):
        super().__init__(str(err))
        self.removed = bool(removed)


def build_repo_webhook_with_candidates(hcfg: dict | None, repo_key: str, owner: str, repo: str,
                                       webhook_url: str, hook_id, candidates) -> dict:
    """按候选令牌逐个「删旧（仅一次）→ 建新」，成功返回 ``hook_id/secret/token_source``。

    Issue #5374 复审 F4：对齐与对账必须同一健壮性——首选令牌被 GitHub 伪 404 时
    对账也要能换下一个候选，不能只对齐支持重试。
    """
    _removed = False
    _last: Exception | None = None
    for source, token in candidates or []:
        try:
            if hook_id and not _removed:
                remove_repo_webhook(hcfg, token, owner, repo, int(hook_id))
                _removed = True
            built = create_repo_webhook(hcfg, token, owner, repo, webhook_url)
            return {"hook_id": built["hook_id"], "secret": built["secret"],
                    "token_source": source}
        except Exception as e:  # noqa: BLE001 - 试下一个候选
            _last = e
            log.warning(f"webhook build candidate source={source} failed for {repo_key}: {e}")
    raise HookBuildError(_last or RuntimeError("no token candidate available"), _removed)


def ensure_github_hook_consistent(hcfg: dict | None, owner: str, repo: str,
                                  webhook_url: str, hook_id, secret: str, token: str,
                                  *, ping_probe=None, ping_verify=None,
                                  repo_key: str = "", actor_user_id="") -> dict:
    """复用后自愈：ping 校验 → 失败删旧重建一次（Issue #5374 复审）。

    「库里有密钥」只说明我们记得一个值，不说明上游 hook 真用这个值（历史错位、
    人工改 hook、token-as-secret 遗留都可能）。复用分支因此要做一次正向校验；
    通过则不动（禁止轮换），失败则删旧 + 用新随机密钥重建一次；重建失败返回
    ``action=error`` 交调用方 loud fail（不再返回「已托管」假成功）。

    返回 ``{"action": healthy|rebuilt|error|skip, "hook_id", "secret", "error"?}``。
    """
    cfg = hcfg or {}
    _noop = {"action": "skip", "hook_id": int(hook_id or 0), "secret": secret or ""}
    if not (hook_id and secret and token):
        return _noop
    from src.domains.mgmt.user.webhook_alignment import (
        PING_MISMATCH, PING_OK, probe_github_webhook_ping,
    )
    if ping_probe is None:
        if ping_verify is not None:
            # 兼容布尔注入（既有用例）：False 视为「确实不一致」才允许重建
            ping_probe = lambda *a: PING_OK if ping_verify(*a) else PING_MISMATCH  # noqa: E731
        else:
            ping_probe = probe_github_webhook_ping
    try:
        _state = ping_probe(token, owner, repo, int(hook_id))
    except Exception as e:  # noqa: BLE001 - 探测异常 = 不可用，不得据此删 hook
        log.warning(f"webhook reuse ping raised ({owner}/{repo}#{hook_id}): {e}")
        _state = "unavailable"
    if _state == PING_OK:
        return {"action": "healthy", "hook_id": int(hook_id), "secret": secret}
    if _state != PING_MISMATCH:
        # 读不到投递/上游不可达：保留现状（不重建），只报 unknown 供调用方记日志
        log.warning(f"webhook reuse ping unavailable ({owner}/{repo}#{hook_id}), keep hook")
        return {"action": "unknown", "hook_id": int(hook_id), "secret": secret}
    # C3（架构守护 F1）：自愈重建同样「删了上游对象」，与 resolve 分支同口径留痕，
    # 否则「某仓 hook 何时被谁替换」在最需要归因的故障态（库有密钥、上游不一致）无行可查。
    _rk = repo_key or f"{owner}/{repo}"
    try:
        built = rebuild_repo_webhook(cfg, token, owner, repo, webhook_url,
                                     hook_id=int(hook_id))
    except Exception as e:  # noqa: BLE001 - 重建失败 loud fail
        audit_webhook_write(
            AUDIT_WEBHOOK_REBUILD,
            {"repo_key": _rk, "provider": _provider_of(_rk),
             "hook_id": int(hook_id or 0), "action": "error",
             "reason": "self_heal_rebuild_failed"},
            actor_user_id=actor_user_id)
        return {"action": "error", "hook_id": int(hook_id), "secret": secret,
                "error": str(e)[:ERR_TEXT_MAX]}
    audit_webhook_write(
        AUDIT_WEBHOOK_REBUILD,
        {"repo_key": _rk, "provider": _provider_of(_rk),
         "hook_id": int(hook_id or 0), "action": "rebuild",
         "reason": "self_heal_ping_mismatch", "new_hook_id": int(built["hook_id"] or 0)},
        actor_user_id=actor_user_id)
    return {"action": "rebuilt", "hook_id": built["hook_id"], "secret": built["secret"]}


def _setup_kwargs_fn(dialect: str):
    """返回 setup_webhook 鉴权参数构造器（入参 secret/wh_token/owner_webhook）。

    Issue #5374 S1：第三参语义统一为 **owner_webhook**（此前传 `use_path_b`）。
    GitHub owner 模式此前传 `use_path_b=False` → 下发 `{}` →
    `setup_github_webhook` 回落调用方 token，构成「token 即密钥」的第二入口；
    现在只要 owner 模式且密钥非空就下发 `webhook_secret`，密钥缺失则不下发，
    由 `setup_github_webhook` 生成随机密钥并回写 `managed_repos.webhook_secret`
    （回读确认；写失败删掉刚建的 hook 并 loud fail），不再静默用 token 顶上。
    """
    def _github_style(secret: str, _wh_token: str, owner_webhook: bool) -> dict:
        return {"webhook_secret": secret} if (owner_webhook and secret) else {}

    def _gitee_style(secret: str, wh_token: str, owner_webhook: bool) -> dict:
        # 2026-12-19（无灰度）：hook password 只能是随机密钥。空 secret 一律 fail-closed，
        # 绝不回落 wh_token（那等于把访问凭据写进平台 hook）。
        if not secret:
            raise RuntimeError(
                "_gitee_style: secret 为空（禁止用方言 token 充当 hook password；"
                "调用方须生成仓库级随机密钥）")
        return {"webhook_password": secret}

    if dialect == "github_web":
        return _github_style
    return _gitee_style


# ===== Issue #5374 S1：托管复用判定（唯一实现） =====
#: resolve_webhook_reuse 的 action 取值
WEBHOOK_REUSE_CREATE = "create"
WEBHOOK_REUSE_REUSE = "reuse"
WEBHOOK_REUSE_REBUILD = "rebuild"
WEBHOOK_REUSE_ERROR = "error"

#: <undecided> 错误文本截断长度（日志/审计 detail）——与 webhook_alignment 的
#: `_ERR_TEXT_MAX` 同源，全仓只此一处定义；具体值待按目标列宽与日志检索需要定。
ERR_TEXT_MAX = 200

#: C3：托管/修复路径破坏性动作的审计事件名（与 background 的 `webhook.align` /
#: `rebuild` / `stale_clear` 同前缀口径，便于按前缀检索整条链路）
AUDIT_WEBHOOK_REBUILD = "webhook.rebuild"
AUDIT_WEBHOOK_STALE_CLEAR = "webhook.stale_clear"


def audit_webhook_write(event_type: str, detail: dict, *, actor_user_id="") -> None:
    """写一条托管/修复路径的动作留痕（C3：删旧 hook / 重建 / 清密钥必须可归因）。

    `detail` 只放结构（repo_key/provider/hook_id/action/reason/result），**绝不含
    密钥或令牌值**；审计写失败只告警——留痕不得反过来阻断托管主流程。
    """
    try:
        from src.domains.mgmt.auth.audit import log_audit as _log_audit

        # CS2-04：`user_id` 是「被操作的用户」。webhook 操作的对象是仓库，不是用户，
        # 因此只落 `operator_id`（谁做的），不把操作者混进「该用户被操作」的检索维度。
        _log_audit(event_type, user_id=0,
                   operator_id=actor_user_id or 0, detail=dict(detail))
    except Exception as e:  # noqa: BLE001 - 审计失败不阻断托管/修复
        log.warning(f"webhook audit failed ({event_type}): {e}")


def _provider_of(repo_key: str) -> str:
    """repo_key → provider（审计 detail 用；解析失败按默认平台）。"""
    try:
        from src.kernel.repo_key import parse_repo_key as _parse

        return _parse(repo_key or "")[0]
    except Exception:  # noqa: BLE001
        return ""


def owner_webhook_mode(hcfg: dict | None, use_path_b: bool) -> bool:
    """webhook 鉴权是否必须用仓库所有者令牌（路径 B / GitHub 方言）——唯一实现。

    GitHub 只允许仓库 admin 管理 webhook；平台机器人通常只有 push，用它建 hook 会被
    上游伪造成 404「仓库不存在」。该方言因此恒走「所有者令牌 + 随机密钥」，与是否
    配置了全局 bot token 无关（bot 仍负责回帖/推分支）。

    Issue #5374：实现从路由层下沉到本模块，路由层 `_owner_webhook_mode` 与
    `webhook_alignment` 的存量对齐/对账都委托这里，避免「同一判定两份实现」漂移。
    """
    return bool(use_path_b) or ((hcfg or {}).get("webhook_dialect") == "github_web")


def new_webhook_secret() -> str:
    """生成 webhook 验签密钥。

    Issue #5374：**只在 create / rebuild 分支调用**——reuse 分支必须原样沿用库内
    密钥，另生成新值会把「库新、VCS 旧」的错位再制造一遍（投递全量 403）。
    """
    import secrets as _secrets

    return _secrets.token_urlsafe(32)


# ===== 2026-12-19：hook password 与访问凭据分离（恒随机密钥，无开关）=====
# 缺陷：gitee_v5 方言路径 A 曾把全局 bot token 当 hook password 下发；平台 hooks 列表
# 会把 password 明文回显给仓库管理员 → 全局 bot token 直接泄露（跨仓写权限）。
# 修法（无灰度、无回退开关）：hook password 恒为仓库级随机密钥，落 webhook_secret
# （信封加密）与 rc webhook 行；任何访问凭据都不可能再进入平台 hook 配置。


def resolve_hosting_webhook_secret(*, generate=None) -> str:
    """托管入口统一的「本次 hook password」：恒为仓库级随机密钥。

    历史 owner_webhook 形态差异已消失，不再接受该参数，避免读者误以为密钥形态
    仍取决于 owner/路径。
    """
    return (generate or new_webhook_secret)()


def resolve_webhook_reuse(hcfg: dict | None, repo_key: str, existing_id: int | None,
                          owner_webhook: bool, *, stored_secret: str | None = None,
                          remove_args: tuple | None = None,
                          remove_args_provider=None,
                          verify_args_provider=None, actor_user_id="",
                          webhook_url: str = "") -> dict:
    """四个托管入口共用的「复用 or 删旧重建」判定（Issue #5374 B 档唯一实现）。

    决策表（2026-12-19 无灰度后路径 A 也恒写仓库级随机密钥）：

    | 条件 | action | secret / verified |
    |---|---|---|
    | `existing_id` 为空 | `create` | 库内有则沿用，否则新生成 |
    | 库内 secret 非空且平台可回读、上游 password 一致 | `reuse` | 库内 secret 原样，`verified=True` |
    | 库内 secret 非空且平台可回读、上游 password 不一致 | `rebuild` | 新生成（删旧 hook，避免「库内新/上游旧」错位） |
    | 库内 secret 非空、GitHub ping 校验健康 | `reuse` | 库内 secret，`verified=True`，reason=`stored_secret_verified` |
    | 库内 secret 非空、GitHub ping 发现不一致并已自愈重建 | `reuse` | 新 secret/hook，`verified=True`、`rebuilt=True` |
    | 库内 secret 非空且上游不可判定（读取/ping 失败） | `reuse` | 库内 secret，`verified=False`，reason=`stored_secret_upstream_unverified` |
    | 库内 secret 非空、无校验能力/未提供校验参数 | `reuse` | 库内 secret，`verified=None`（未校验） |
    | 库内 secret 空 | `rebuild` | 新生成（旧 hook 是 token-as-secret，不可沿用） |
    | `remove_webhook` 失败 / 不可用 / 返回 False | `error` | 空，且调用方不得写 secret / token |

    GitCode/Gitee（gitee_v5 方言）复用前会回读 hooks 列表的 password 做比对；
    GitHub 方言不回报 password，通过 `verify_webhook_reuse` 方言回调（默认
    `ensure_github_hook_consistent`）做 ping 校验：健康则复用，mismatch 则自愈重建
    （返回 `rebuilt=True`），unavailable/unknown 保留原 hook 且 `verified=False`。
    存量错位仓自动在复用入口收敛，轮换引擎仍负责全量兜底。

    参数：
      `hcfg`         平台卡派生配置（需含 `remove_webhook`，与 find/setup 同源）；
      `repo_key`     带平台前缀的仓键（库内 secret 由此读取）；
      `existing_id`  同 URL 已有 hook id（空 → 无 hook）；
      `owner_webhook` 签名兼容保留，不再参与判定（路径 A/B 均使用库内随机密钥）；
      `stored_secret` 显式传入的库内密钥（默认自行读 `managed_repos.webhook_secret`）；
      `remove_args`  `(api_token, owner, repo)`，rebuild 时用于删旧 hook；
      `remove_args_provider` 惰性版本（无参可调用，返回同一 tuple），仅在确定
                     要 rebuild/删旧时求值；纯复用与 verify 分支不得求值它（取令牌
                     可能写 host_status 或抛 400，不能污染复用结果）；
      `verify_args_provider` 校验专用惰性 tuple（可选，无副作用）；未提供时回退
                     显式 `remove_args`，仍拿不到校验参数则按未校验 `verified=None`；
      `actor_user_id` 触发本次判定的操作者（写审计用；后台任务可留空）；
      `webhook_url`   本次注册/匹配的 hook 地址，GitHub ping 校验必需。

    返回 `{"action", "secret", "hook_id", "reason", "verified", "rebuilt"}`：
      `create`/`rebuild` → `hook_id=0`，调用方按 secret 建新 hook；
      `reuse` → `hook_id=existing_id`，调用方直接用（**绝不重新生成密钥**）；
        `verified=True` 上游 password 已回读一致或 GitHub ping 重建成功；
        `False` 上游读取/ping 失败不可校验；`None` 无校验能力或未提供校验参数；
        `rebuilt=True` 表示本次已在上游完成删旧重建（action 仍归 `reuse`）。
      `error` → `hook_id=existing_id`，调用方必须结构化失败（不写 secret、不写 token）。
    """
    cfg = hcfg or {}
    # owner_webhook 仅保留调用方签名兼容；2026-12-19 起路径 A/B 复用判定同口径。
    _ = owner_webhook

    if stored_secret is None:
        try:
            from src.domains.mgmt.user.db import get_webhook_secret as _stored

            stored_secret = _stored(repo_key) or ""
        except Exception as e:  # noqa: BLE001 - 读失败按「无密钥」处理，走重建
            log.warning(f"resolve_webhook_reuse: read stored secret failed ({repo_key}): {e}")
            stored_secret = ""
    stored = str(stored_secret or "")

    def _result(action: str, secret: str, hook_id: int | None, reason: str) -> dict:
        out = {"action": action, "secret": secret,
               "hook_id": int(hook_id or 0), "reason": reason,
               "verified": None, "rebuilt": False}
        # C3：凡是「动上游对象」的分支都留痕——create（新建 hook）、rebuild（删旧建新）、
        # error（该删而没删成）。reuse 纯复用不动上游，不在此列（否则日常托管刷满审计链）。
        if action in (WEBHOOK_REUSE_CREATE, WEBHOOK_REUSE_REBUILD, WEBHOOK_REUSE_ERROR):
            _action = {WEBHOOK_REUSE_CREATE: "create",
                       WEBHOOK_REUSE_REBUILD: "rebuild"}.get(action, "error")
            audit_webhook_write(
                AUDIT_WEBHOOK_REBUILD,
                {"repo_key": repo_key, "provider": _provider_of(repo_key),
                 # 记「被判定/被删的那条 hook」（create 时 0，rebuild 时是刚删掉的旧 id）
                 "hook_id": int(existing_id or 0),
                 "action": _action,
                 "reason": reason},
                actor_user_id=actor_user_id)
        return out

    if not existing_id:
        # 无同 URL hook → 建新，密钥恒为随机（2026-12-19：不再有"token 当 secret"分支）
        return _result(WEBHOOK_REUSE_CREATE, stored or new_webhook_secret(), 0, "no_hook")

    _upstream_mismatch = False
    if stored:
        # 库内密钥即已注册密钥：原样复用（另生成会让上游与库内错位）。
        # 但复用前必须回读上游 password 比对：存量仓可能库内已是随机密钥、
        # 上游仍是旧 token，直接复用会返回假成功（GitCode/Gitee hooks 回显 password）。
        _read_pw = cfg.get("read_webhook_password")
        _v_args = tuple(remove_args) if remove_args else None
        if callable(_read_pw) and _v_args and len(_v_args) >= 3:
            try:
                _upstream_pw = _read_pw(_v_args[0], _v_args[1], _v_args[2], existing_id)
            except Exception as e:  # noqa: BLE001 - 读失败按未校验处理，不静默当真
                log.warning(f"resolve_webhook_reuse: read upstream password failed "
                            f"({repo_key}, hook={existing_id}): {type(e).__name__}: {e}")
                _upstream_pw = None
            if _upstream_pw is None:
                log.warning(f"resolve_webhook_reuse: upstream password unverifiable "
                            f"({repo_key}, hook={existing_id}); reusing stored secret without verification")
                _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id,
                               "stored_secret_upstream_unverified")
                _res["verified"] = False
                return _res
            if str(_upstream_pw) == stored:
                _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id, "stored_secret")
                _res["verified"] = True
                return _res
            # 上游仍是旧值：删旧重建，不能假重复用
            _upstream_mismatch = True
        else:
            _verify = cfg.get("verify_webhook_reuse")
            if not callable(_verify) and cfg.get("webhook_ping_selfheal"):
                _verify = (lambda c, token, owner, repo, url, hid, sec,
                                  repo_key="", actor_user_id="": ensure_github_hook_consistent(
                                      c, owner, repo, url, hid, sec, token,
                                      repo_key=repo_key, actor_user_id=actor_user_id))
            _vargs = tuple(remove_args) if remove_args else None
            if callable(_verify) and webhook_url:
                if _vargs is None and callable(verify_args_provider):
                    try:
                        _vargs = tuple(verify_args_provider() or ())
                    except Exception as e:  # noqa: BLE001 - 取不到校验令牌只影响可校验性
                        log.warning(f"resolve_webhook_reuse: verify token unavailable "
                                    f"({repo_key}, hook={existing_id}): {e}")
                        _vargs = None
            if callable(_verify) and _vargs and len(_vargs) >= 3 and webhook_url:
                try:
                    _health = _verify(cfg, _vargs[0], _vargs[1], _vargs[2], webhook_url,
                                      existing_id, stored, repo_key=repo_key,
                                      actor_user_id=actor_user_id) or {}
                except Exception as e:  # noqa: BLE001 - 探测异常按未校验，保留 hook
                    log.warning(f"resolve_webhook_reuse: verify reuse raised "
                                f"({repo_key}, hook={existing_id}): {e}")
                    _health = {"action": "unknown"}
                _act = str(_health.get("action") or "unknown")
                if _act == "healthy":
                    _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id,
                                   "stored_secret_verified")
                    _res["verified"] = True
                    return _res
                if _act == "rebuilt":
                    _res = _result(WEBHOOK_REUSE_REUSE, str(_health.get("secret") or stored),
                                   int(_health.get("hook_id") or existing_id),
                                   "stored_secret_rebuilt_after_ping")
                    _res["verified"] = True
                    _res["rebuilt"] = True
                    return _res
                if _act == "error":
                    return _result(WEBHOOK_REUSE_ERROR, "", existing_id, "ping_rebuild_failed")
                _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id,
                               "stored_secret_upstream_unverified")
                _res["verified"] = False
                return _res
            _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id, "stored_secret")
            _res["verified"] = None
            return _res

    # 库内无密钥（或上游 password 与库内不一致）：旧 hook 只能删旧重建。
    reason = "upstream_mismatch" if _upstream_mismatch else "stored_secret_missing"
    remove = cfg.get("remove_webhook")
    args = tuple(remove_args) if remove_args else None
    if args is None and callable(remove_args_provider):
        # 只有确定要 rebuild（需要删旧）才求值取令牌，纯复用不触发
        try:
            args = tuple(remove_args_provider() or ())
        except Exception as e:  # noqa: BLE001 - 取不到令牌 → 结构化失败，不静默复用
            log.warning(
                f"resolve_webhook_reuse: remove_args_provider failed ({repo_key}, "
                f"reason={reason}): {e}")
            args = None
    if not callable(remove) or not args:
        # 无法删旧却要走 rebuild：静默复用等于让该仓继续 403，故响亮失败
        log.warning(
            f"resolve_webhook_reuse: rebuild required but remove unavailable "
            f"({repo_key}, reason={reason})")
        return _result(WEBHOOK_REUSE_ERROR, "", existing_id, "remove_unavailable")
    try:
        _removed = remove(*args, existing_id)
    except Exception as e:  # noqa: BLE001 - 删旧失败即 loud fail，不写任何凭据
        log.warning(
            f"resolve_webhook_reuse: remove old webhook failed (loud fail, no secret written) "
            f"{repo_key} hook={existing_id}: {e}")
        return _result(WEBHOOK_REUSE_ERROR, "", existing_id, "remove_failed")
    if _removed is False:
        log.warning(
            f"resolve_webhook_reuse: remove old webhook returned false (loud fail, no secret written) "
            f"{repo_key} hook={existing_id}")
        return _result(WEBHOOK_REUSE_ERROR, "", existing_id, "remove_failed")
    return _result(WEBHOOK_REUSE_REBUILD, new_webhook_secret(), 0, reason)


_GITHUB_API_BASE = "https://api.github.com"

def remove_github_webhook(api_token: str, owner: str, repo: str, webhook_id: int,
                          api_base: str = _GITHUB_API_BASE) -> bool:
    """删除 GitHub 仓库上的 webhook。"""
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks/{webhook_id}"
    _github_req("DELETE", url, api_token)
    return True

def remove_github_collaborator(api_token: str, owner: str, repo: str, username: str) -> bool:
    """移除 GitHub 仓库协作者（DELETE /repos/{owner}/{repo}/collaborators/{username}）。"""
    if not username or not api_token:
        return False
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _github_req("DELETE", url, api_token)
        return True
    except RuntimeError as e:
        log.warning(f"remove_github_collaborator failed: {e}")
        return False

def _github_check_installation(api_token: str) -> str:
    """检测 GitHub App installation 状态，返回用户可操作的错误提示。"""
    try:
        inst_data = _github_req("GET", f"{_GITHUB_API_BASE}/user/installations?per_page=1", api_token)
        inst_count = inst_data.get("total_count", 0) if isinstance(inst_data, dict) else 0
    except Exception:
        inst_count = -1

    if inst_count == 0:
        return (
            "GitHub App 未安装到您的账户，无法创建仓库。"
            "请前往 https://github.com/settings/apps → 点击您的 App → Install App → 安装到个人账户，"
            "然后重新登录。"
        )
    return (
        "GitHub App 已安装但 Administration 权限不足。"
        "请在 GitHub App 设置页 Repository permissions → Administration 设为 Read and write，"
        "然后撤销授权（https://github.com/settings/applications）并重新登录。"
    )

_GITHUB_RENAME_HINT = (
    "仓库可能已改名（上游 3xx 重定向未跟随）：请核对 owner/repo 是否为仓库最新名称，"
    "或用改名后的仓库名重试"
)


def _api_base_of(url: str) -> str:
    """url → scheme://host[:port]（用于在同源上拼回查 URL，不写死 api.github.com）。"""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except Exception:  # noqa: BLE001 - 畸形 URL 按「不可派生」处理
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _full_name_from_api_url(url: str) -> str:
    """上游 API URL → `owner/repo`（`/repos/{owner}/{repo}/…` 形态）；其它形态返空串。"""
    try:
        segments = [s for s in urllib.parse.urlsplit(url or "").path.split("/") if s]
    except Exception:  # noqa: BLE001
        return ""
    if len(segments) >= 3 and segments[0].lower() == "repos":
        owner = urllib.parse.unquote(segments[1])
        repo = urllib.parse.unquote(segments[2])
        return f"{owner}/{repo}" if owner and repo else ""
    return ""


def _repo_id_from_api_url(url: str) -> str:
    """上游 API URL → 仓库 id（`/repositories/{id}/…` 形态）；其它形态返空串。

    GitHub 的仓库改名重定向落点就是 id 形式（用户反馈 22917：Location=
    `https://api.github.com/repositories/1445031888`），是改名映射的天然主键。
    """
    try:
        segments = [s for s in urllib.parse.urlsplit(url or "").path.split("/") if s]
    except Exception:  # noqa: BLE001
        return ""
    if len(segments) >= 2 and segments[0].lower() == "repositories":
        return segments[1] if segments[1].isdigit() else ""
    return ""


def _canonical_from_repo_id(repo_id: str, base_url: str, token: str) -> str:
    """仓库 id → 规范 `owner/repo`（先查改名缓存，miss 才回查一次上游）。"""
    from src.kernel import repo_rename

    cached = repo_rename.full_name_for_id("github", repo_id)
    if cached:
        return cached
    base = _api_base_of(base_url)
    if not base:
        return ""
    try:
        data = _github_req("GET", f"{base}/repositories/{repo_id}", token=token,
                           _resolve_rename=False)
    except Exception as e:  # noqa: BLE001 - 回查失败不影响本次请求结果
        log.debug(f"_canonical_from_repo_id: lookup {repo_id} failed: {e}")
        return ""
    if not isinstance(data, dict):
        return ""
    full = str(data.get("full_name") or "").strip()
    return full if "/" in full else ""


def _remember_github_rename(requested_url: str, final_url: str, token: str) -> None:
    """请求被上游重定向后，把「旧名 → 新名」写入以仓库 id 为主键的缓存（Issue #5407）。

    两条落点形态都支持：
    - `Location: /repos/{new_owner}/{new_repo}/…` → 直接解析新名；
    - `Location: /repositories/{id}/…` → 用 id 回查 `full_name`（结果进 id 缓存，
      后续同仓请求不再回查）。
    """
    from src.kernel import repo_rename

    old_full = _full_name_from_api_url(requested_url)
    if not old_full:
        return
    repo_id = _repo_id_from_api_url(final_url)
    new_full = _full_name_from_api_url(final_url)
    if not new_full and repo_id:
        new_full = _canonical_from_repo_id(repo_id, final_url, token)
    if not new_full:
        return
    repo_rename.remember_rename("github", repo_id, old_full, new_full,
                                source="upstream_redirect")


def _redact_url_query(url: str) -> str:
    """URL 只保留 scheme://host/path：query 可能带凭据（如 access_token），不进对外文案。"""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except Exception:  # noqa: BLE001
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _redirect_actionable_message(err: urllib.error.HTTPError, url: str,
                                 body_text: str = "") -> str:
    """3xx 未能跟随 → 面向使用者的可操作文案（不含 token、不出现裸 HTTPError 文案）。"""
    from src.kernel.upstream_http import location_of as _location_of

    location = _location_of(getattr(err, "headers", None))
    shown = _redact_url_query(location)
    parts = [f"{_GITHUB_RENAME_HINT}（HTTP {err.code}）"]
    if shown and _api_base_of(location) and _api_base_of(location) != _api_base_of(url):
        parts.append(f"上游重定向到异域 {shown}，已拒绝跨域跟随（凭据不外带）")
    elif shown:
        parts.append(f"上游重定向落点 {shown}")
    else:
        parts.append("上游 3xx 未携带 Location，无法自动跟随")
    if body_text:
        parts.append(f"上游响应: {body_text.strip()[:200]}")
    return "；".join(parts)


# 配置项：env GITHUB_GET_ATTEMPTS / GITHUB_RETRY_BACKOFF_BASE_SECONDS。
# 五源来源未确认前不写入具体默认值：未配置或非法时不做重试/退避，
# <undecided: 需要上游 GitHub 错误率/限流配额与重试收益测量>、
# <undecided: 需要上游错误恢复时延测量>，登记见
# docs/10-design/grape-context/pending-values.md。
def _github_get_attempts() -> int | None:
    raw = str(os.environ.get("GITHUB_GET_ATTEMPTS", "")).strip()
    if not raw or not re.fullmatch(r"\d*[1-9]\d*", raw):
        return None
    return int(raw)


def _github_retry_backoff_base_seconds() -> float | None:
    raw = str(os.environ.get("GITHUB_RETRY_BACKOFF_BASE_SECONDS", "")).strip()
    if not raw or not re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return None
    value = float(raw)
    return value if math.isfinite(value) else None


def _read_github_body(resp) -> str:
    raw = resp.read()
    if isinstance(raw, bytes):
        encoding = ""
        try:
            encoding = str(resp.headers.get("Content-Encoding") or "").lower() if resp.headers else ""
        except Exception:  # noqa: BLE001 - 响应头缺失/异常不影响解码
            encoding = ""
        if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode()
    return raw


def _github_retry_delay_seconds(attempt: int, attempts: int) -> float | None:
    base = _github_retry_backoff_base_seconds()
    if base is None or base == 0 or attempt <= 0:
        return None
    ceiling = base * (2 ** max(0, attempt - 1))
    cap = base * (2 ** max(0, attempts - 1))
    return random.uniform(0.0, min(ceiling, cap))


def _is_transient_transport_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    return isinstance(exc, (http.client.HTTPException, ConnectionError, TimeoutError))


def _github_req_with_headers(method: str, url: str, token: str = "",
                             body: dict | None = None,
                             _resolve_rename: bool = True) -> tuple[dict, dict]:
    """GitHub API 请求，返回 ``(解析后的 JSON, 响应头小写映射)``。

    Issue #3386：部分能力只能从响应头判断（如 ``X-OAuth-Scopes``），
    原 ``_github_req`` 直接丢弃 headers。这里保留完整响应头，供 scope 探测使用；
    ``_github_req`` 继续委托本函数，保持存量调用方零改动。

    Issue #5407（仓库改名 307/308）：
    - 请求走上游唯一入口 `open_with_policy`，由 `_FollowOnceRedirect` 跟随一次并
      原样重放（301/302/307/308 保留 method/body/头），替换 urllib 默认语义
      （默认对 307/308 的 POST 直接抛错、301/302 又降级成 GET）；
    - 跟随后的落点由 `resp.geturl()` 取到，解析出规范 ``owner/repo`` 并写入
      仓库 id 主键的改名缓存（``_remember_github_rename``）；
    - 无法跟随（跨域 / 无 Location / 二次 3xx）不再裸露 ``HTTP Error 307``，
      而是抛带「仓库可能已改名」指引的 ``UpstreamAPIError``。
    - ``_resolve_rename=False``：回查规范名时的内部调用，跳过改名回写（防递归）。
    """
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "gzip",
        "User-Agent": "Grape-DevOps",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # A13（架构守护 F1）：urllib 出站此前没有任何 client span（otel 只 hook requests /
    # httpx），ping / deliveries / hooks 这些上游调用在 Tempo 上完全不可见。这里是
    # GitHub HTTP 的唯一入口，插一次即覆盖全部调用点；target 只取 host 首段 + path
    # （token 在 header，不进 span）。
    import time as _time
    _t0 = _time.monotonic()
    from urllib.parse import urlparse as _urlparse
    _p = _urlparse(url)
    # host 全量保留（`api.github.com` 的首段只是 "api"，不足以定位依赖）；token 在
    # header，path 不含凭据，故 host+path 是可安全落 span 的形态。
    _span_target = "%s%s" % (_p.netloc or "", _p.path or "")
    from src.kernel.otel import external_call_span
    try:
        with external_call_span("vcs", _span_target,
                                {"vcs.method": method, "vcs.path": _span_target}) as _span:
            from src.kernel.upstream_http import open_with_policy as _open_policy
            # Issue #5407：上游唯一入口跟随一次 3xx（307/308 原样重放），由
            # `_FollowOnceRedirect` 保证 method/body 不丢；urllib 默认对 307 POST 直接抛错。
            _attempts = _github_get_attempts() if method.upper() == "GET" else None
            _attempt = 1
            while True:
                try:
                    with _open_policy(req, timeout=upstream_timeout_seconds()) as resp:
                        raw = _read_github_body(resp)
                        resp_headers = {str(k).lower(): str(v)
                                        for k, v in (resp.headers.items() if resp.headers else [])}
                        _final_url = str(getattr(resp, "geturl", lambda: url)() or url)
                        _status = int(getattr(resp, "status", 0) or 0)
                    break
                except Exception as _re:
                    if (_attempts is None or _attempt >= _attempts
                            or not _is_transient_transport_error(_re)):
                        raise
                    log.warning(f"vcs upstream github {method} {_p.path or '/'} transient "
                                f"{type(_re).__name__}: {_re}; retry {_attempt}/{_attempts - 1}")
                    delay = _github_retry_delay_seconds(_attempt, _attempts)
                    if delay is not None:
                        time.sleep(delay)
                    _attempt += 1
            if _resolve_rename:
                # Issue #5407：跟随后的落点解析出规范 owner/repo，写入改名缓存。
                try:
                    if _final_url and _final_url != url:
                        _remember_github_rename(url, _final_url, token)
                except Exception as _rn_e:  # noqa: BLE001 - 改名回写失败不影响请求
                    log.debug(f"_github_req_with_headers: rename remember skipped: {_rn_e}")
            if _span is not None:
                try:
                    _span.set_attribute("http.status_code", _status)
                except Exception:  # noqa: BLE001 - 属性写入绝不影响请求
                    pass
            log.info(f"vcs upstream github {method} {_p.path or '/'} -> "
                     f"{_status} {(_time.monotonic() - _t0) * 1000:.0f}ms")
            if raw.strip():
                return json.loads(raw), resp_headers
            return {}, resp_headers
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        from src.kernel.upstream_http import is_redirect_code as _is_redirect

        if _resolve_rename and _is_redirect(e.code):
            raise UpstreamAPIError(method, url, e.code,
                                   _redirect_actionable_message(e, url, raw),
                                   provider="GitHub") from None
        raise UpstreamAPIError(method, url, e.code, raw, provider="GitHub")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Cannot reach GitHub API: {e.reason}")


def _github_req(method: str, url: str, token: str = "", body: dict | None = None,
                _resolve_rename: bool = True) -> dict:
    """GitHub 请求的薄封装：返回解析后的 JSON。

    端点若返回列表（分页/列表类），本层按上游原样返回同一对象；调用方按端点语义取用。
    """
    data, _headers = _github_req_with_headers(method, url, token=token, body=body,
                                              _resolve_rename=_resolve_rename)
    return data


def parse_x_oauth_scopes(headers) -> "set[str] | None":
    """从响应头解析 X-OAuth-Scopes（Issue #3386；大小写不敏感）。

    返回：``set[str]``（含空集合=明确无 scope）；``None``=头缺失（未知）。
    独立于 ``get_github_token_scopes``：token 校验路径已拿到同一响应，
    复用这里的解析即可，避免重复 GET /user。
    """
    raw = None
    for key, value in (headers or {}).items():
        if str(key).lower() == "x-oauth-scopes":
            raw = value
            break
    if raw is None:
        return None
    return {s.strip() for s in str(raw).split(",") if s.strip()}


def get_github_token_scopes(token: str) -> "set[str] | None":
    """读取 GitHub Token 的 OAuth scope 集合（Issue #3386）。

    - 来源：``GET https://api.github.com/user`` 的 ``X-OAuth-Scopes`` 响应头
      （GitHub classic PAT / OAuth token 唯一可枚举的真实授权来源）。
    - 返回：``set[str]``（解析成功，空集合=明确无 scope）；``None``=未知
      （头缺失，常见于 fine-grained PAT / GitHub App token / 代理缓存；探测失败也按未知处理）。
    - 约定：**未知不误判阻断**，调用方只提示，不放行也不拒绝。
    """
    if not token:
        return None
    try:
        _data, headers = _github_req_with_headers(
            "GET", f"{_GITHUB_API_BASE}/user", token=token)
    except Exception as e:
        log.warning(f"get_github_token_scopes: probe failed: {e}")
        return None
    return parse_x_oauth_scopes(headers)


def fetch_github_repos_with_role(api_token: str) -> list[dict]:
    """获取用户的 GitHub 仓库列表。
    返回：[{"full_name": "owner/repo", "owner": "owner", "name": "repo", "is_admin": bool}, ...]
    """
    if not api_token:
        raise RuntimeError("GitHub API Token 未配置")
    repos = []
    page = 1
    while True:
        url = f"{_GITHUB_API_BASE}/user/repos?per_page=100&page={page}&sort=full_name"
        data = _github_req("GET", url, api_token)
        items = data if isinstance(data, list) else []
        if not items:
            break
        for r in items:
            full_name = r.get("full_name", "")
            if not full_name or "/" not in full_name:
                continue
            perm = r.get("permissions") or {}
            is_admin = bool(perm.get("admin")) if isinstance(perm, dict) else False
            repos.append({
                "full_name": full_name,
                "owner": full_name.split("/", 1)[0],
                "name": full_name.split("/", 1)[1],
                "is_admin": is_admin,
                "created_at": r.get("created_at", "") or "",
            })
        if len(items) < 100:
            break
        page += 1
    return repos

def find_existing_github_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                                 api_base: str = _GITHUB_API_BASE) -> int | None:
    """检查 GitHub 仓库是否已有指向 webhook_url 的 webhook。

    三态契约：返回 id = 命中；返回 None = 读到完整 hooks 列表且无匹配（确认不存在，
    空列表同样是尚无 hook 的常态）；非列表响应与上游异常抛出（无法判定——GitHub
    权限不足返回 403/404 而不是空列表，因此空列表不可能是「缺 scope」）。
    D105-19：api_base 从平台卡派生（github_web 方言家族通用），默认 github.com。
    """
    if not webhook_url:
        raise WebhookLookupUncertain("find_existing_github_webhook: webhook_url missing")
    from src.kernel.config import log as _log
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    hooks = _github_req("GET", url, api_token)
    _found = pick_hook_id(hooks,
                          lambda h: hook_url(h, CONFIG_URL_FIELD) == webhook_url,
                          label="find_existing_github_webhook", owner=owner, repo=repo)
    if _found is None and not hooks:
        # 空列表 = 尚无 hook（权限不足由 GitHub 以 403/404 返回并抛出），首次托管常态。
        _log.info(f"find_existing_github_webhook: no hooks for {owner}/{repo}")
    return _found


def setup_github_webhook(api_token: str, owner: str, repo: str, webhook_url: str, webhook_secret: str = "",
                         api_base: str = _GITHUB_API_BASE) -> int:
    """在 GitHub 仓库上创建 webhook，返回 webhook_id。

    Issue #5374 S2/C：**删除「缺 secret 就用调用方 token 顶上」的缺省**。token 是
    OAuth 凭据，会随刷新/重新授权漂移，一旦当验签密钥写进 hook，GitHub 侧投递
    （`X-Hub-Signature-256` 用库内密钥算）与 hook 内 token 立刻不一致 → 全量 403，
    且库侧看不出任何异常。缺省密钥时由本函数生成随机密钥并**回写
    `managed_repos.webhook_secret`**（回读确认），token 只用于鉴权建/删 hook；
    回写失败则删掉刚建的 hook 并响亮失败，绝不留「上游新密钥、库内旧值」。
    """
    _generated = False
    if not webhook_secret:
        webhook_secret = new_webhook_secret()
        _generated = True
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    body = {
        "name": "web",
        "active": True,
        "events": ["push", "issues", "pull_request", "issue_comment", "create", "release"],
        "config": {
            "url": webhook_url,
            "content_type": "json",
            "secret": webhook_secret,
            "insecure_ssl": "0",
        },
    }
    result = _github_req("POST", url, api_token, body)
    hook_id = result.get("id", 0)
    if not hook_id:
        raise RuntimeError(f"Created GitHub webhook but got no id: {json.dumps(result, ensure_ascii=False)[:200]}")
    if _generated:
        # 生成的密钥必须落库并与上游一致：回写失败就删掉刚建的 hook（不留半套状态）
        from src.domains.mgmt.user.db import set_managed_repo_webhook_secret
        _repo_key = f"github:{owner}/{repo}"
        if not set_managed_repo_webhook_secret(_repo_key, webhook_secret):
            try:
                remove_github_webhook(api_token, owner, repo, hook_id)
            except Exception as _re:  # noqa: BLE001 - 清理失败不掩盖根因
                log.warning(f"setup_github_webhook: cleanup after persist failure failed "
                            f"{owner}/{repo}#{hook_id}: {_re}")
            raise RuntimeError(
                "setup_github_webhook: generated webhook_secret could not be persisted "
                f"({_repo_key}); hook {hook_id} removed to avoid signature mismatch (Issue #5374)")
        log.info(f"setup_github_webhook: generated and persisted webhook_secret for {_repo_key}")
    return hook_id


def _gitlab_pid(owner: str, repo: str) -> str:
    """GitLab 项目标识（兼容垫片：实现已收口到 src.kernel.vcs_gitlab_hooks）。"""
    from src.kernel.vcs_gitlab_hooks import project_path

    return project_path(owner, repo)


def find_existing_gitlab_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                                 api_base: str = "") -> "int | None":
    """查已有同 URL 的 GitLab hook（Issue #3580；唯一实现源=kernel.vcs_gitlab_hooks）。

    查询失败必须传播（吞成 None 会让调用方当作「确认不存在」再建重复钩子）；
    只有分页读完且无匹配时才返回 None。
    """
    from src.kernel.vcs_gitlab_hooks import find_hook

    try:
        return find_hook(api_base, api_token, owner, repo, webhook_url)
    except Exception as e:
        log.warning(f"find_existing_gitlab_webhook failed {owner}/{repo}: {e}")
        raise


def setup_gitlab_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                         webhook_password: str = "", api_base: str = "") -> int:
    """建 GitLab hook；密钥必填，**禁止**复用 api_token（Issue #3580 复审）。

    实现收口到 src.kernel.vcs_gitlab_hooks.setup_hook（provider 侧同源委托），
    此处只做 mgmt 侧异常类型适配。
    """
    from src.kernel.vcs_gitlab_hooks import GitLabHookError, setup_hook

    try:
        return setup_hook(api_base, api_token, owner, repo, webhook_url, webhook_password)
    except GitLabHookError as e:
        if e.status_code == 0:
            # 入参/invariant 错误（缺密钥）：直接 RuntimeError，别伪装成上游 4xx
            raise RuntimeError(e.message) from None
        raise UpstreamAPIError(e.method, e.url, e.status_code, e.message, provider="GitLab") from None


def remove_gitlab_webhook(api_token: str, owner: str, repo: str, webhook_id: int,
                          api_base: str = "") -> bool:
    """删 GitLab hook；上游 404 视为幂等成功（Issue #3580 复审）。"""
    from src.kernel.vcs_gitlab_hooks import remove_hook

    return remove_hook(api_base, api_token, owner, repo, webhook_id)


_WEBHOOK_FUNC_FAMILIES: dict[str, tuple] = {
    "github_web": (find_existing_github_webhook, setup_github_webhook, remove_github_webhook),
    "gitee_v5": (find_existing_webhook, setup_webhook, remove_webhook),
    # Issue #3580：GitLab v4 /projects/{id}/hooks 家族（自建实例复用）
    "gitlab_v4": (find_existing_gitlab_webhook, setup_gitlab_webhook, remove_gitlab_webhook),
}


def _github_token_scopes(api_token: str) -> str | None:
    """经典 PAT 的 x-oauth-scopes；细粒度 PAT / 读取失败返回 None。

    细粒度 PAT 不返回该响应头（权限由细粒度权限集控制，无法从这里自查）。
    """
    req = urllib.request.Request(
        f"{_GITHUB_API_BASE}/user",
        headers={
            "Authorization": f"Bearer {api_token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Grape-DevOps",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.headers.get("x-oauth-scopes")
    except Exception:
        return None


# ── Issue #4301 (second batch): workflow capability across the push chain ──────
# #3386 covers the binding-time probe + warning for user PATs. The items added
# here are the ones it does not cover: bot credentials, the spec-stage blocker,
# and a diagnosis that follows the credential that actually pushes.

def workflows_write_from_scopes(scopes: "str | None") -> "bool | None":
    """Three-state workflow capability from a raw X-OAuth-Scopes header value.

    Thin adapter over ``parse_x_oauth_scopes`` (#3386) so the bot-facing entry
    points that only hold the raw header string reuse the same parser instead of
    carrying a second implementation: header present -> True/False, header
    absent (fine-grained PAT / App token) -> None (unknown, never blocks).
    """
    if scopes is None:
        return None
    parsed = parse_x_oauth_scopes({"X-OAuth-Scopes": scopes})
    return None if parsed is None else ("workflow" in parsed)


# Issue #6174：探测器注册表——能力绑定集中一处，调用点零平台分支。
# 键 = provider，值 = 本模块内实现函数名（按函数名间接取，导入顺序无关）。
# 是否「该平台门禁 workflow 写」不在这里登记：那由平台卡 workflows_write 决定
# （见 workflows_probe_supported），两件事分开，避免平台名成为判定维度。
_WORKFLOW_SCOPE_PROBES: dict[str, str] = {
    "github": "get_github_token_scopes",
}


def workflows_probe_supported(provider: str) -> bool:
    """卡驱动：该平台按凭据 scope 门禁 workflow 写、且登记了 scope 枚举实现 → 才探测。

    Issue #6174：判定只读平台卡 ``workflows_write``（``platform_gates_workflow_write``），
    并与探测器注册表取交集；不再维护平台名集合（R-vcs-S5）。GitCode/Gitee 卡声明
    ``workflows_write=True``（无 workflow scope 概念）→ 恒 False，避免 #4301 实测的
    89 仓误报阻断；未知/未注册平台同样 False（不误报）。
    """
    p = str(provider or "").strip().lower()
    if not p or not _WORKFLOW_SCOPE_PROBES.get(p):
        return False
    try:
        from src.domains.runtime.public import platform_gates_workflow_write
        return bool(platform_gates_workflow_write(p))
    except Exception as e:  # noqa: BLE001 - 取卡通道故障按「不门禁」处理（不误报）
        log.debug(f"workflows_probe_supported: gate read failed {p}: {e}")
        return False


def probe_workflow_token_scopes(provider: str, token: str) -> "set[str] | None":
    """按注册表探测 token 的 OAuth scope 集合（None = 未登记平台/探测失败/未知）。

    Issue #6174：把推送预检里对 ``get_github_token_scopes`` 的直接依赖收敛到这里，
    调用方只传 provider，不判断平台名（零平台分支）。
    """
    name = _WORKFLOW_SCOPE_PROBES.get(str(provider or "").strip().lower(), "")
    fn = globals().get(name) if name else None
    if fn is None or not token:
        return None
    try:
        return fn(token)
    except Exception as e:  # noqa: BLE001 - 探测失败=未知，调用方按未知态处理
        log.warning(f"probe_workflow_token_scopes failed provider={provider}: {e}")
        return None


# Blocker wording per credential level: same failure, different remedy.
_WORKFLOWS_BLOCKER_TEXTS = {
    "pat": (
        "当前凭据缺少 workflow 权限：涉及 .github/workflows 的推送会被 GitHub "
        "拒绝。请重新绑定含 workflow 权限的 GitHub PAT（经典 PAT 勾选 workflow；"
        "细粒度 PAT 勾选 Workflows: Read and write）后再执行该任务。"),
    "repo_bot": (
        "本仓库绑定的仓库级 Bot 凭据缺少 workflow 权限：涉及 .github/workflows 的推送"
        "会被 GitHub 拒绝。请用含 workflow 权限的令牌重新绑定仓库 Bot（经典 PAT 勾选 "
        "workflow；细粒度 PAT 勾选 Workflows: Read and write）后再执行该任务。"),
    "global_bot": (
        "平台全局 Bot 凭据缺少 workflow 权限：涉及 .github/workflows 的推送会被 GitHub "
        "拒绝。请管理员在平台配置里换成含 workflow 权限的 Bot 令牌（经典 PAT 勾选 "
        "workflow；细粒度 PAT 勾选 Workflows: Read and write）后再执行该任务。"),
    "login_channel": (
        "当前只走 GitHub 登录授权推送，而登录渠道申请的 scope 未含 workflow：涉及 "
        ".github/workflows 的推送会被 GitHub 拒绝。请管理员把登录渠道 scope 加上 "
        "workflow，用户重新授权一次；或改绑含 workflow 权限的 GitHub PAT。"),
}

# Where a platform-level bot capability is stored (meta, 'true'/'false' per provider).
_GLOBAL_BOT_WORKFLOWS_META = "global_bot_{provider}_workflows_write"


def _login_channel_scope(provider: str) -> str:
    """Login channel scope currently requested (admin value first, file card fallback)."""
    try:
        from src.domains.mgmt.auth.providers import get_provider as _gp
        return str(((_gp(provider) or {}).get("scope")) or "")
    except Exception:
        return ""


def _login_channel_scope_has(provider: str, name: str) -> "bool | None":
    """Whether the login channel requests ``name`` (None = channel declares no scope).

    Channel cards separate scopes with spaces while the X-OAuth-Scopes header uses
    commas, so both separators are accepted here (splitting on commas only would
    report "workflow missing" for a channel that already requests it).
    """
    scopes = _login_channel_scope(provider)
    if not scopes.strip():
        return None
    parts = {p for p in __import__("re").split(r"[,\s]+", scopes) if p}
    return name in parts


def _has_user_pat(user_id: str, provider: str) -> bool:
    """Whether a PAT row exists for the user (regardless of its capability declaration).

    Needed because ``credential_workflows_write`` returns None both for "row exists but
    nothing was declared" and "no row at all"; only the second one may fall back to the
    login-channel verdict, since ``fetch_user_token`` prefers ``<p>_pat`` over OAuth.
    """
    try:
        from src.kernel.ports import tokens as _tokens
        return bool(_tokens.get_credential(str(user_id), provider, kind="pat"))
    except Exception:
        return False


def _repo_bot_workflows_write(repo_key: str) -> "bool | None":
    """Repository bot capability from the rc table (cred_type='workflows_write')."""
    try:
        from src.domains.insight.public import repo_credential_value as _rcv
        raw = str(_rcv(repo_key, "workflows_write") or "").strip().lower()
    except Exception:
        return None
    return True if raw == "true" else (False if raw == "false" else None)


def _global_bot_workflows_write(provider: str) -> "bool | None":
    """Platform bot capability from meta (never probed -> None)."""
    try:
        from src.domains.mgmt.user.db import get_meta_value
        raw = str(get_meta_value(_GLOBAL_BOT_WORKFLOWS_META.format(provider=provider)) or "")
    except Exception:
        return None
    raw = raw.strip().lower()
    return True if raw == "true" else (False if raw == "false" else None)


def push_workflows_capability(repo_key: str) -> dict:
    """Workflow capability + credential level of the token that actually pushes (#4301).

    The level comes from ``token_resolver.resolve_exec_token`` — the same chain the
    real push uses (rc bot -> repo bot -> global bot -> user) — so the diagnosis can
    never drift from what would push. Returns
    ``{"capability": True|False|None, "source": "repo_bot"|"global_bot"|"pat"|
    "login_channel"|""}``; None = unknown (never blocks), "" = no usable credential.
    """
    provider = ""
    try:
        from src.kernel.repo_key import parse_repo_key
        provider = parse_repo_key(repo_key or "")[0] or ""
    except Exception:
        provider = ""
    level = ""
    try:
        from src.kernel.token_resolver import resolve_exec_token
        level = str(getattr(resolve_exec_token(repo_key), "level", "") or "")
    except Exception:
        level = ""
    if level in ("rc_bot", "repo_bot"):
        return {"capability": _repo_bot_workflows_write(repo_key), "source": "repo_bot"}
    if level == "global_bot":
        return {"capability": _global_bot_workflows_write(provider), "source": "global_bot"}
    user_id = ""
    try:
        from src.kernel.ports import tokens as _tokens
        user_id = str(_tokens.get_host_user_id(repo_key) or "")
    except Exception:
        user_id = ""
    if user_id not in ("", "0") and provider:
        capability = credential_workflows_write(user_id, provider)
        if capability is not None:
            return {"capability": capability, "source": "pat"}
        # A PAT row can exist while its capability is unknown (fine-grained PAT returns no
        # X-OAuth-Scopes, so the binding precheck persists nothing). The push then uses that
        # PAT -- the login channel is never consulted -- so a channel verdict here would be a
        # false block with a remedy that cannot work (review C-1, PR #2249).
        if _has_user_pat(user_id, provider):
            return {"capability": None, "source": "pat"}
    # Only GitHub publishes the workflow flag as an OAuth scope. Other platforms
    # report coarse strings ("all", "user_info", "openid profile email") where the
    # absence of a "workflow" token carries no meaning -- live probe on 276 managed
    # repos showed 89 gitcode/gitee repos would have been blocked as false positives.
    if provider and workflows_probe_supported(provider):
        has = _login_channel_scope_has(provider, "workflow")
        if has is False:
            return {"capability": False, "source": "login_channel"}
        if has is True:
            # Channel requests workflow, but an existing token may predate the
            # change -> unknown, never a false positive block.
            return {"capability": None, "source": "login_channel"}
    if user_id in ("", "0"):
        return {"capability": None, "source": ""}
    return {"capability": None, "source": "pat"}


def repo_requires_workflow_write(repo_key: str) -> bool:
    """Issue #6174：仓库级「本仓任务需要推送 workflow 文件」开关（默认 False）。

    值存 rc 表 ``cred_type=WORKFLOW_REQUIREMENT_CRED_TYPE``（数据行，零 DDL），
    与 ``workflows_write`` 能力位同门径：读侧不猜、只认显式 ``true``；未配置/读失败
    → False（默认关闭，最小权限；未声明任务的换券行为与既有实现完全一致）。
    """
    if not repo_key:
        return False
    try:
        from src.domains.insight.public import repo_credential_value as _rcv
        raw = str(_rcv(repo_key, WORKFLOW_REQUIREMENT_CRED_TYPE) or "").strip().lower()
    except Exception:  # noqa: BLE001 - 读取故障按默认关处理，不放宽也不误阻断
        return False
    return raw == "true"


def set_repo_requires_workflow_write(repo_key: str, required: "bool | None") -> bool:
    """写仓库级 workflow 需求开关；``None`` = 清除（恢复默认 false）。返回是否写入成功。

    仅接受显式取值：``True`` → 'true'，``False``/``None`` → 删除该行（等价默认关闭，
    避免留下「配了 false」的噪音行）。写失败只记日志、返回 False，不向上抛。
    """
    if not repo_key:
        return False
    try:
        from datetime import datetime, timezone
        from src.domains.insight.public import (
            delete_repo_credential_value as _rc_del,
            upsert_repo_credential_value as _rc_upsert,
        )
    except Exception as e:  # noqa: BLE001
        log.warning(f"set_repo_requires_workflow_write: port unavailable: {e}")
        return False
    try:
        if required is None or required is False:
            _rc_del(repo_key, WORKFLOW_REQUIREMENT_CRED_TYPE)
        else:
            _rc_upsert(repo_key, WORKFLOW_REQUIREMENT_CRED_TYPE, "true",
                       datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"set_repo_requires_workflow_write failed {repo_key}: {e}")
        return False


# 换券端点传入的「实际推送凭据档位」→ 能力位读取口径。
# 档位值来自 routes/repos._repo_platform_token 的 source：``bot`` 或细档位
# ``owner_user`` / ``session_user``（#6174 复审改为透传选择器 stage，不再压平为
# ``user``）；``user`` / ``pat`` 为历史调用面的粗档，保留兼容。
# 所有用户档都读「用户凭据级」能力位（最终推向远端的都是那一枚用户令牌）——
# 漏掉 ``user`` 会让 GitHub 用户 PAT 档在声明必需时恒判未知并被 424 误拦（#6174 复审）。
_USER_CREDENTIAL_SOURCES = ("owner_user", "session_user", "user")


def workflows_capability_for_credential(repo_key: str, provider: str,
                                        credential_source: str = "",
                                        user_id: str = "") -> dict:
    """Issue #6174：按本次换发的凭据档位读 workflow 写能力（三态，廉价、不换 token）。

    与 ``push_workflows_capability`` 的区别：后者重新解析执行令牌（可能触发续期/网络），
    适合 Spec 阶段；本函数只读已落库的能力位（rc 表 / meta / 凭据配置），适合每次
    换券的高频路径。返回 ``{"capability": True|False|None, "source": <档位>}``；
    None = 未知（未探测/未声明），调用方按「声明必需时 fail-closed」处理。

    ``user_id``：仅 ``session_user`` 档使用——下发的是会话用户 PAT，能力位必须读
    **该会话用户**自己的凭据行；归属者（host_user_id）可能是另一个人，读它会 false-pass
    后仍被远端裸拒（#6174 复审）。其余用户档（owner_user / pat / 粗档 user）不变。
    """
    source = str(credential_source or "").strip()
    p = str(provider or "").strip().lower()
    if not repo_key:
        return {"capability": None, "source": source,
                "capability_key": WORKFLOW_CAPABILITY_KEY}
    if source == "bot":
        # 仓库级 Bot 优先于平台级 Bot：rc 位未声明时回落到平台级 meta 位。
        cap = _repo_bot_workflows_write(repo_key)
        if cap is None and p:
            cap = _global_bot_workflows_write(p)
        return {"capability": cap, "source": "bot" if cap is not None else "repo_bot",
                "capability_key": WORKFLOW_CAPABILITY_KEY}
    if source in _USER_CREDENTIAL_SOURCES or source == "pat":
        uid = str(user_id or "").strip()
        if source != "session_user" or not uid:
            # owner_user / pat / 粗档 user：下发的是归属者令牌，读归属者能力位。
            # session_user 未给 id 时同样回落归属者（历史调用面兼容），但不静默猜。
            try:
                from src.kernel.ports import tokens as _tokens
                uid = str(_tokens.get_host_user_id(repo_key) or "")
            except Exception:  # noqa: BLE001 - 取不到归属者按未知处理
                uid = ""
        if uid in ("", "0") or not p:
            return {"capability": None, "source": source or "pat",
                    "capability_key": WORKFLOW_CAPABILITY_KEY}
        return {"capability": credential_workflows_write(uid, p),
                "source": "pat",
                "capability_key": WORKFLOW_CAPABILITY_KEY}
    # criteria_user（受控判据仓用户 PAT 通道）/ 空档 / 其他：无已落库能力位可读 → 未知
    return {"capability": None, "source": source or "unknown",
            "capability_key": WORKFLOW_CAPABILITY_KEY}


def workflow_probe_token(repo_key: str) -> str:
    """Issue #6174：取推送链路实际令牌，供 scope 探测（失败/无凭据 → 空串，不阻断）。

    与 ``push_workflows_capability`` 同源（都走 ``resolve_exec_token``），
    因此「探测的是哪一枚令牌」恒等于「真正会推送的令牌」，不会漂移。
    """
    try:
        from src.kernel.token_resolver import resolve_exec_token
        res = resolve_exec_token(repo_key or "")
        return str(getattr(res, "token", "") or "")
    except Exception as e:  # noqa: BLE001 - 探测令牌取不到=未知，调用方按未知处理
        log.debug(f"workflow_probe_token failed {repo_key}: {e}")
        return ""


def workflows_capability_blocker(user_id, provider: str,
                                 task_requires_workflows: bool = False,
                                 repo_key: str = "") -> str:
    """Spec-stage blocker (#4301): only an explicit False blocks; unknown never does.

    With ``repo_key`` the verdict follows the credential that actually pushes;
    without it, the legacy behaviour (user PAT only) is kept for old callers.
    """
    if not task_requires_workflows:
        return ""
    source = "pat"
    capability = credential_workflows_write(user_id, provider)
    if repo_key:
        got = push_workflows_capability(repo_key)
        capability = got.get("capability")
        source = got.get("source") or ""
    if capability is not False:
        return ""
    return _WORKFLOWS_BLOCKER_TEXTS.get(source) or _WORKFLOWS_BLOCKER_TEXTS["pat"]


def probe_github_repo_create(api_token: str, owner: str = "", private: bool = True
                             ) -> "tuple[bool | None, str]":
    """无副作用探测 GitHub token 是否有建仓权限。

    返回 (结论, 说明)：False=确定无权限；True=可建仓；None=无法判定（调用方不应阻断）。

    - 经典 PAT：读 x-oauth-scopes；私有仓需 repo，公开仓 repo/public_repo 均可。
    - 细粒度 PAT：GitHub 没有权限自查端点。用一次「非法仓库名」的 POST 触发权限层：
      403 → 无权限；422 → 有权限（请求体校验在权限之后，不会真正建仓）。
    """
    if not api_token:
        return False, "未配置 GitHub Token"
    scopes = _github_token_scopes(api_token)
    if scopes is not None:
        if "repo" in scopes:
            return True, ""
        if "public_repo" in scopes and not private:
            return True, ""
        return False, (
            "当前 GitHub 经典 PAT 缺少建仓权限：私有仓库需要 repo scope，"
            "公开仓库至少需要 public_repo scope。请更新 Token 后重试"
        )

    login = get_user_github_login(api_token)
    target = (owner or "").strip()
    if target and login and target.lower() == login.lower():
        target = ""
    endpoint = (
        f"{_GITHUB_API_BASE}/orgs/{urllib.parse.quote(target, safe='')}/repos"
        if target else f"{_GITHUB_API_BASE}/user/repos"
    )
    try:
        # 名字含空格必定非法：有权限时 422，无权限时权限层先返回 403；不会产生仓库
        _github_req("POST", endpoint, api_token,
                    {"name": "invalid repo name with spaces", "private": True,
                     "auto_init": False})
    except RuntimeError as e:
        msg = str(e)
        if "403" in msg:
            return False, (
                "当前 GitHub 凭据没有创建仓库权限：细粒度 PAT 需 "
                "Repository creation（或 Administration）Read and write，"
                "且 Repository access 选 All repositories；经典 PAT 需 repo scope。"
                "请更新 Token 后重试，或先在 GitHub 手动建仓再关联"
            )
        if "422" in msg:
            return True, ""
        return None, f"GitHub 权限探测失败（不阻断创建）：{msg[:160]}"
    return None, "GitHub 权限探测未得到预期拒绝（不阻断创建）"


# 建仓权限探测能力注册表（同上：实现绑定集中在一处，调用方零平台分支）。
_REPO_CREATE_PROBES = {}
_REPO_CREATE_PROBES["github"] = "probe_github_repo_create"


def probe_repo_create(provider: str, api_token: str, owner: str = "",
                      private: bool = True) -> "tuple[bool | None, str]":
    """按 provider 探测建仓权限；未登记平台返回 (None, '')，不阻断创建。"""
    name = _REPO_CREATE_PROBES.get(str(provider or "").strip().lower())
    fn = globals().get(name) if name else None
    if fn is None:
        return None, ""
    return fn(api_token, owner=owner, private=private)


def get_user_github_login_status(api_token: str) -> tuple[str, int]:
    """Issue #3563: (login, status) 变体——透出上游状态码，不抛契约不变（同 GitCode 版）。"""
    if not api_token:
        return "", -1
    try:
        data = _github_req("GET", f"{_GITHUB_API_BASE}/user", api_token)
        login = data.get("login", "") or ""
        log.info(f"get_user_github_login: ok (login={login})")
        return login, 0
    except UpstreamAPIError as e:
        log.warning(f"get_user_github_login failed (status={e.status_code}): {e.message[:120]}")
        return "", e.status_code
    except RuntimeError as e:
        log.warning(f"get_user_github_login failed: {e}")
        return "", -1

def get_user_github_login(api_token: str) -> str:
    """获取当前 token 的 GitHub 登录用户名。

    Issue #3563：变薄包装——失败返回空串的既有契约不变；需要上游状态码的
    调用方改用 get_user_github_login_status。
    """
    login, _status = get_user_github_login_status(api_token)
    return login

def get_github_repo_permissions(api_token: str, owner: str, repo: str) -> dict | None:
    """获取 token 持有者对指定仓库的权限（GET /repos/{owner}/{repo}）。

    返回 permissions dict：{admin, maintain, push, triage, pull}。
    只需 pull 权限即可调用——bot 用自己的 token 查自己对该仓库的权限。
    失败返回 None。
    """
    if not api_token:
        return None
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}"
    try:
        data = _github_req("GET", url, api_token)
        return data.get("permissions") or {}
    except RuntimeError as e:
        log.warning(f"get_github_repo_permissions failed: {e}")
        return None

def add_github_collaborator(api_token: str, owner: str, repo: str, username: str, permission: str = "push") -> bool:
    """将用户添加为 GitHub 仓库协作者（PUT /repos/{owner}/{repo}/collaborators/{username}）。
    
    GitHub 会自动发送邀请，被邀请方需 accept 才生效。
    permission: pull / push / admin（OAuth App token 不支持 maintain/triage）
    默认 push（可读写代码），admin 仓库 owner 可用 maintain/admin。
    已是成员时返回 True（幂等）。
    """
    if not username or not api_token:
        return False
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _github_req("PUT", url, api_token, {"permission": permission})
        return True
    except RuntimeError as e:
        # 403 = 已是 collaborator（GitHub 返回 403 而非 200）
        if "403" in str(e):
            return True
        log.warning(f"add_github_collaborator failed: {e}")
        return False

def accept_github_invite(api_token: str, owner: str, repo: str) -> bool:
    """接受 GitHub 仓库邀请（PATCH /user/repository_invitations）。
    
    GitHub 的邀请 accept 需要用被邀请方的 token。
    先列出邀请找到 invitation_id，再 accept。
    """
    if not api_token:
        return False
    try:
        invites = _github_req("GET", f"{_GITHUB_API_BASE}/user/repository_invitations?per_page=50", api_token)
        if not isinstance(invites, list):
            return False
        target = f"{owner}/{repo}".lower()
        for inv in invites:
            inv_repo = (inv.get("repository") or {}).get("full_name", "").lower()
            if inv_repo == target:
                inv_id = inv.get("id")
                if inv_id:
                    _github_req("PATCH", f"{_GITHUB_API_BASE}/user/repository_invitations/{inv_id}", api_token, {})
                    log.info(f"accept_github_invite: accepted {target} (id={inv_id})")
                    return True
        log.info(f"accept_github_invite: no matching invite for {target} (total={len(invites)})")
        return False
    except RuntimeError as e:
        log.warning(f"accept_github_invite failed: {e}")
        return False

def get_github_collaborator_permission_status(api_token: str, owner: str, repo: str,
                                              username: str) -> dict:
    """GitHub 成员权限 + 上游状态：``{"status": int, "role": str}``（CS3-01）。

    旧函数把 401/403/404 吞成 ""，调用方无法判断「确定无权限」。这里保留状态码
    （200/401/403/404，网络错误 0），role 取 role_name 或 permission。
    """
    if not username or not api_token:
        return {"status": 0, "role": ""}
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}/permission"
    try:
        data = _github_req("GET", url, api_token)
        role = (data.get("role_name") or data.get("permission") or "")
        return {"status": 200, "role": str(role)}
    except RuntimeError as e:
        log.warning(f"get_github_collaborator_permission failed: {e}")
        return {"status": _extract_http_code(e) or 0, "role": ""}


def get_github_collaborator_permission(api_token: str, owner: str, repo: str, username: str) -> str:
    """查看 GitHub 仓库成员权限（GET /repos/{owner}/{repo}/collaborators/{username}/permission）。
    
    返回 permission role_name（如 admin/maintain/push），失败返回空字符串。
    注意：需要 admin 权限的 token（通常用仓库 owner 的 token，不是 bot 自己的 token）。
    """
    return get_github_collaborator_permission_status(api_token, owner, repo, username)["role"]

def check_github_is_collaborator(api_token: str, owner: str, repo: str, username: str) -> bool:
    """检查用户是否已是仓库 collaborator（GET /repos/{owner}/{repo}/collaborators/{username}）。
    
    204 = 是 collaborator，404 = 不是。
    需要 push 权限的 token（仓库 owner 的 token 即可）。
    """
    if not username or not api_token:
        return False
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _github_req("GET", url, api_token)
        return True  # 200 = 是 collaborator
    except RuntimeError as e:
        if "404" in str(e):
            return False  # 不是 collaborator
        # 204 也可能被 _github_req 当作异常（空 body）
        if "204" in str(e) or "No Content" in str(e):
            return True
        log.warning(f"check_github_is_collaborator failed: {e}")
        return False

def create_github_repo(api_token: str, name: str, description: str = "", private: bool = False,
                       owner: str = "", path: str = "", auto_init: bool = False,
                       default_branch: str = "") -> dict:
    """创建空仓库（个人空间 POST /user/repos，指定 owner 时 POST /orgs/{owner}/repos）。

    GitHub 的仓库路径恒等于仓库名，path 参数仅为与服务端统一签名而保留（忽略）。
    """
    if not api_token:
        raise RuntimeError("GitHub API Token 未配置")
    owner = (owner or "").strip()
    target_branch = (default_branch or "").strip()
    # 所选 owner 是当前 token 用户本人时走个人空间：GitHub 的
    # POST /orgs/{login}/repos 对个人账号恒 404（创建组织弹窗默认选中的就是
    # 「个人」空间，曾导致 GitHub 组织仓库 provisioning 直接失败）。
    if owner and get_user_github_login(api_token).strip().lower() == owner.lower():
        owner = ""
    # GitHub 建仓接口不支持 default_branch；自定义默认分支必须先用 auto_init
    # 生成首个分支，再调分支改名接口（改名默认分支即默认分支改名）。
    if target_branch and target_branch != "main":
        auto_init = True
    body = {
        "name": name,
        "description": description,
        "private": bool(private),
        "auto_init": bool(auto_init),
    }
    endpoint = (f"{_GITHUB_API_BASE}/orgs/{urllib.parse.quote(owner, safe='')}/repos"
                if owner else f"{_GITHUB_API_BASE}/user/repos")
    try:
        result = _github_req("POST", endpoint, api_token, body)
    except RuntimeError as e:
        if "403" in str(e) and "Resource not accessible by integration" in str(e):
            # 检测 installation 状态，区分"未安装"和"权限不足"
            _hint = _github_check_installation(api_token)
            raise RuntimeError(_hint) from e
        if "403" in str(e) and "Resource not accessible by personal access token" in str(e):
            # 细粒度 PAT 权限模型：建仓需要 Administration=write（组织仓库还需授予该组织）
            raise RuntimeError(
                "当前 GitHub 凭据是细粒度 PAT，缺少创建仓库权限（需 Administration: Write；"
                "在组织下建仓还需为该组织授权）。请到设置页更新 GitHub Token 后重试；"
                "或先在 GitHub 手动创建仓库，再用组织页「添加关联仓库」绑定"
            ) from e
        raise
    full_name = result.get("full_name", "")
    if not full_name:
        raise RuntimeError(f"创建仓库成功但未返回仓库信息: {json.dumps(result, ensure_ascii=False)[:200]}")
    if target_branch and target_branch != "main":
        initial_branch = str(result.get("default_branch") or "main").strip() or "main"
        if initial_branch != target_branch:
            _owner, _repo = full_name.split("/", 1) if "/" in full_name else (owner, name)
            try:
                _repo_url = (f"{_GITHUB_API_BASE}/repos/"
                             f"{urllib.parse.quote(_owner, safe='')}/"
                             f"{urllib.parse.quote(_repo, safe='')}")
                _github_req(
                    "POST",
                    f"{_repo_url}/branches/"
                    f"{urllib.parse.quote(initial_branch, safe='')}/rename",
                    api_token,
                    {"new_name": target_branch},
                )
                # GitHub 分支改名不会自动改默认分支，需再 PATCH 一次。
                _github_req("PATCH", _repo_url, api_token,
                            {"default_branch": target_branch})
                result["default_branch"] = target_branch
                log.info(
                    f"create_github_repo: default branch {initial_branch} -> "
                    f"{target_branch} for {full_name}")
            except Exception as exc:  # noqa: BLE001 - 建仓成功但改名失败保留仓库
                log.warning(
                    f"create_github_repo: rename default branch failed "
                    f"{full_name} {initial_branch}->{target_branch}: {exc}")
    return result

def credential_workflows_write(user_id: str, provider: str) -> "bool | None":
    """D105-18 委托：见 token_resolver.credential_workflows_write。"""
    from src.kernel.token_resolver import credential_workflows_write as _cww
    return _cww(user_id, provider)

def _host_of_url(url: str) -> str:
    """从 git remote URL 提 host（含 user:token@ 形态）。

    D105-17 fail-closed：解析失败/空 host 返回空串，由调用方显式报错——
    不再回退 "gitcode.com"（存量兜底会把非 gitcode 平台的失败静默伪装成
    gitcode 语义）。
    """
    try:
        from urllib.parse import urlparse
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""

def _webhook_path_from_card(provider: str, fallback: str) -> str:
    """D12/W3：webhook 回调后缀优先取平台卡 webhook_path，无卡用历史默认。"""
    try:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(provider)
        if card is not None:
            return card.webhook_path
    except Exception:
        pass
    return fallback

def resolve_bot_username(provider: str) -> str:
    """bot 身份统一来源链（F-C/Issue #5302）。

    平台行 `bot_username` 是唯一可写事实；空时用卡文件 `bot_username`
    作默认/首次种子。**不再回落跨平台 pool / meta 单值源**（会串号）。
    未知/未配卡平台 fail-closed 显式 ValueError（D105-17）。
    """
    from src.domains.mgmt.user.db import _platform_bot_username

    _plat_name = _platform_bot_username(provider)
    if _plat_name:
        return _plat_name
    if provider not in _KNOWN_VCS_PROVIDERS():
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：无 bot 身份来源且未配置平台卡。"
            f"请在平台卡（src/vcs/platform_card）中配置该平台（含 bot_username）后重试"
        )
    return _card_bot_username(provider)

def _KNOWN_VCS_PROVIDERS():
    """D109 判据收敛：已知平台集合 = 能力视图（存量三平台 ∪ 平台卡 ∪ 表内平台）。"""
    from src.domains.platform.public import known_providers
    return known_providers()

def _card_bot_username(provider: str) -> str:
    """卡默认 bot 身份——**实现只有一处**（mgmt/user/db.py）；此处是保留既有
    打桩点的转发别名，不复制失败语义（QA 第 2 轮：同名两实现会让异常口径分叉）。"""
    from src.domains.mgmt.user.db import _card_bot_username as _impl
    return _impl(provider)

"""GitCode 存量实现模块——平台通用能力请走 src/token_resolver 适配器端口。

D105-17 治理定位：本模块只承载 GitCode 存量 API 实现（v5 家族请求、邀请制
协作、webhook 增删查）与 GitHub 专属方言函数（github webhook 函数指针表）。
跨平台通用能力（建仓/列仓/权限/webhook 端口）一律走 src/token_resolver 的
VCSProvider 适配器端口（create_provider 工厂分派）。未知/未配卡平台
fail-closed：不再静默回退 gitcode（_host_of_url / resolve_bot_username /
get_hosting_provider_config / push_template 目标卡均为显式报错或卡派生）。
"""

# S90/D66：模板源平台 tarball 下载器分派表（源平台=模板来源，非目标仓库平台）。
# 表内为「需要平台专属取件形态」的存量实现；表外平台一律按平台卡派生
# （见 _template_source_downloader），不再回落到 gitcode 下载器。
_TEMPLATE_SOURCE_DOWNLOADERS = {
    "github": lambda source_repo, workdir, tmp, token: _download_and_extract_tarball(
        f"https://api.github.com/repos/{source_repo}/tarball", workdir, tmp,
        headers=({"Authorization": f"token {os.environ.get('GITHUB_TOKEN', '')}"}
                 if os.environ.get("GITHUB_TOKEN") else {})),
    "gitcode": _download_gitcode_tarball,
}

# 卡驱动通用归档下载的默认分支（模板源未声明分支时）
_TEMPLATE_SOURCE_DEFAULT_REF = "main"


def _download_card_archive(card, source_repo: str, workdir: str, tmp: str,
                           token: str, ref: str = "") -> None:
    """按平台卡 download_base 下载模板源归档（通用 tarball，git init 收口）。

    路径形态按卡方言派生（方言是卡字段，非平台名）：gitlab 方言
    `{base}/{o}/{r}/-/archive/{ref}/{r}-{ref}.tar.gz`；github/v5 方言
    `{base}/{o}/{r}/archive/refs/heads/{ref}.tar.gz`（raw 系基址同形）。
    鉴权按卡 api_auth 派生（private_token → PRIVATE-TOKEN，其余 Bearer）。
    """
    base = (getattr(card, "download_base", "") or "").rstrip("/")
    if not base:
        raise RuntimeError(
            f"模板源平台 '{card.provider}' 的平台卡未声明 download_base："
            "无法下载模板源归档（改为在 configs/platforms/<provider>.json "
            "配置 download_base，或改用 source='local'/有下载器实现的源平台）")
    _ref = ref or _TEMPLATE_SOURCE_DEFAULT_REF
    _path = (source_repo or "").strip().strip("/")
    _owner, _, _repo = _path.partition("/")
    if not _owner or not _repo:
        raise RuntimeError(f"模板源仓库标识非法（需 owner/repo）: {source_repo!r}")
    if getattr(card, "dialect", "") == "gitlab":
        url = f"{base}/{_owner}/{_repo}/-/archive/{_ref}/{_repo}-{_ref}.tar.gz"
    else:
        url = f"{base}/{_owner}/{_repo}/archive/refs/heads/{_ref}.tar.gz"
    headers: dict = {}
    if token:
        if getattr(card, "api_auth", "") == "private_token":
            headers = {"PRIVATE-TOKEN": token}
        else:
            headers = {"Authorization": f"Bearer {token}"}
    _download_and_extract_tarball(url, workdir, tmp, headers=headers or None)


def _template_source_downloader(source_platform: str, ref: str = ""):
    """解析模板源下载器：分派表优先，表外按平台卡 download_base 派生。

    无卡/卡未声明 download_base → 显式可读报错（fail-closed：不再静默用
    gitcode 下载器拉 gitee/gitlab 源模板）。返回签名
    (source_repo, workdir, tmp, token) -> None 的可调用对象。
    """
    _impl = _TEMPLATE_SOURCE_DOWNLOADERS.get(source_platform)
    if _impl is not None:
        return _impl
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(source_platform)
    if card is None:
        raise ValueError(
            f"模板源平台 '{source_platform}' 无平台卡：无法派生模板下载方式。"
            "请在 configs/platforms/ 配置该平台卡（含 download_base）后重试")
    return lambda source_repo, workdir, tmp, token: _download_card_archive(
        card, source_repo, workdir, tmp, token, ref=ref)


# ── 协作者增删家族（B 批 2026-11-13）：与 webhook 三件套同一分派轴 ──
# 路由层不再写 `if provider == "github": add_github_collaborator / else
# add_collaborator`；新平台卡声明已支持方言即复用家族，零代码接入。
# 按名字注册（惰性解析）：注册表持有函数对象会让存量测试的 patch（模块属性）
# 失效——patch 只换模块属性，家族表里的旧引用仍是真函数。用 globals()[name]
# 在调用期解析，测试接缝始终有效。
_COLLAB_FUNC_NAMES = {
    "github_web": ("add_github_collaborator", "remove_github_collaborator"),
    "gitee_v5": ("add_collaborator", "remove_collaborator"),
}


def get_collaborator_funcs(provider: str):
    """返回该平台的 (add, remove) 协作者函数对（卡驱动，未支持方言 fail-closed）。"""
    from src.domains.runtime.public import get_platform_card
    _pc = get_platform_card(provider)
    if _pc is None:
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：未配置平台卡，无法派生协作者能力。")
    _wd = getattr(_pc, "webhook_dialect", "") or ""
    _names = _COLLAB_FUNC_NAMES.get(_wd)
    if _names is None:
        raise ValueError(
            f"平台 '{provider}' 协作者形态未支持（webhook_dialect={_wd!r}）："
            f"请声明已实现的方言（{'/'.join(_COLLAB_FUNC_NAMES)}）")
    return tuple(globals()[n] for n in _names)


# ── bot 权限判定 / 邀请接受家族（B 批续，2026-11-13）：与协作者家族同轴分派 ──
def _gh_bot_is_maintainer(bot_token: str, owner: str, repo: str, bot_username: str = "") -> bool:
    _perm = get_github_repo_permissions(bot_token, owner, repo)
    return bool(_perm and (_perm.get("admin") or _perm.get("maintain") or _perm.get("push")))


def _gc_bot_is_maintainer(bot_token: str, owner: str, repo: str, bot_username: str = "") -> bool:
    perm = get_member_permission(bot_token, owner, repo, bot_username)
    try:
        return bool(perm and int(perm.get("access_level") or 0) >= 40)
    except (TypeError, ValueError):
        return False


_BOT_MAINTAINER_NAMES = {
    "github_web": "_gh_bot_is_maintainer",
    "gitee_v5": "_gc_bot_is_maintainer",
}
_INVITE_PERMISSION = {"github_web": "push", "gitee_v5": "maintainer"}

# agent git 凭据的仓 token 读取器登记（B 批：repos.py 不再按平台名分派）
_REPO_TOKEN_GETTERS = {
    # 键必须是 **provider**，不能用 webhook_dialect：gitee_v5 被 gitcode 与 gitee
    # 共用，按方言登记会让 gitee 仓走 GitCode 的读取器（读 gitcode 凭据 → 随 Basic
    # 认证发往 gitee.com，跨平台凭据错发；QA C1 2026-11-13 实锤）。
    # 未登记的 provider（如 gitee/gitlab）落 _repo_platform_token 的端口分支，
    # 走 get_user_token_for / TokenResolver，provider 语义天然正确。
    "github": {
        "bot": ("src.domains.mgmt.user.db", "get_github_token"),
        "user": ("src.api.deps", "get_user_github_token_with_refresh"),
        "use_provider_key": True,
    },
    "gitcode": {
        "bot": ("src.domains.mgmt.user.db", "get_gitcode_token"),
        "user": ("src.api.deps", "get_user_token_with_refresh"),
        "use_provider_key": False,
    },
}
_ACCEPT_NAMES = {"github_web": "accept_github_invite", "gitee_v5": "accept_invite_for_repo"}


def _dialect_of(provider: str) -> str:
    from src.domains.runtime.public import get_platform_card
    _pc = get_platform_card(provider)
    if _pc is None:
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：未配置平台卡，无法派生协作者能力。")
    return getattr(_pc, "webhook_dialect", "") or ""


def repo_token_getters(provider: str) -> dict:
    """agent git 凭据的 bot/user token 读取器（**按 provider** 登记，未登记=走端口）。

    键是 provider 而不是 webhook_dialect：方言表达的是 webhook/协作者形态家族，
    不表达「token 落在哪个平台的库里」；gitee_v5 被 gitcode 与 gitee 共用，按方言
    分发会把 gitee 仓的凭据读成 gitcode 的（跨平台凭据错发）。
    use_provider_key 表示读仓 token 时 repo_key 是否带平台前缀（GitHub 系带，
    GitCode 存量数据无前缀）。
    """
    return dict(_REPO_TOKEN_GETTERS.get(provider, {}))


def bot_is_maintainer(provider: str, bot_token: str, owner: str, repo: str,
                      bot_username: str = "") -> bool:
    """bot 是否已是该仓库 maintainer 及以上（方言分派，调用方零平台分支）。"""
    _wd = _dialect_of(provider)
    _name = _BOT_MAINTAINER_NAMES.get(_wd)
    if _name is None:
        raise ValueError(f"平台 '{provider}' bot 权限判定未支持（webhook_dialect={_wd!r}）")
    return globals()[_name](bot_token, owner, repo, bot_username)


def invite_permission_for(provider: str) -> str:
    """邀请协作者时的 permission 值（方言派生：github 系=push / gitee 系=maintainer）。"""
    return _INVITE_PERMISSION.get(_dialect_of(provider), "push")


def vcs_user_login(provider: str, token: str) -> str:
    """token 持有者在该平台的登录名（卡驱动 /user；空串=无法确认）。"""
    from src.domains.mgmt.vcs import create_provider
    info = create_provider(provider).verify_token(token)
    if not isinstance(info, dict):
        return ""
    # login 是跨平台口径；GitLab 原生字段是 username，适配器未归一的历史实现也要兼容
    return str(info.get("login") or info.get("username") or "")


def credential_username_mismatch_detail(repo_key: str, provider: str,
                                        detail: str = "") -> dict:
    """仓库凭据保存期「用户名/令牌不可派生」的结构化 400 detail（Issue #6100）。

    basic_password 平台的克隆用户名必须由令牌派生；保存时若无法解析出 login，
    直接把问题前移到托管阶段，而不是等克隆时被上游 403（再被误判成网络/工作区）。
    文案只带 repo_key / provider，不含令牌。
    """
    from src.kernel.credential_errors import credential_error_detail

    out = credential_error_detail("CREDENTIAL_USERNAME_MISMATCH", provider)
    out["repo_key"] = repo_key
    if detail:
        out["message"] += f"（{detail}）"
    return out


def repo_bot_clone_username_required(repo_key: str, provider: str,
                                     bot_username: str) -> bool:
    """该仓库凭据是否必须能派生出 clone 用户名（Issue #6100）。

    `clone_auth=basic_password` 且保存时未解析出 login → 必须拒绝保存。
    非 basic_password 平台沿用常量用户名，不需要该约束。
    """
    if bot_username:
        return False
    try:
        from src.domains.runtime import public as _runtime_public

        return _runtime_public.clone_auth(provider) == "basic_password"
    except Exception:  # noqa: BLE001 - 取卡失败按未要求处理，不阻断既有保存链
        return False



def vcs_token_login_status(provider: str, token: str) -> dict:
    """令牌持有者登录名 + 上游状态码：``{"status": int, "login": str}``（Issue #5464 Finding-A）。

    用于仓库级凭据未登记 bot_username 的老数据：失效令牌恰恰 probe 不出 login，
    此时不能直接判 ``unknown`` 而放过自愈——先看令牌本身是否还有效。
    """
    _prov = (provider or "").strip().lower()
    from src.domains.mgmt.vcs import resolve_provider
    adapter = resolve_provider(_prov)
    if adapter is None:
        # 未知/未装卡平台 fail-closed：不得落 GitCode 兜底打 /user，其 401 会被
        # 调用方判 invalid 后误清该平台凭据（违反权限三态 unknown 不删凭据）。
        return {"status": 0, "login": ""}
    try:
        return adapter.token_login_status(token)
    except Exception as e:
        return {"status": _extract_http_code(e) or 0, "login": ""}


def _token_login_status_github(token: str) -> dict:
    try:
        data = _github_req("GET", "https://api.github.com/user", token)
    except Exception as e:
        return {"status": _extract_http_code(e) or 0, "login": ""}
    return {"status": 200, "login": str((data or {}).get("login") or "")}


def _token_login_status_gitcode(token: str) -> dict:
    try:
        data = _req("GET", f"{API_BASE}/user", token)
    except Exception as e:
        return {"status": _extract_http_code(e) or 0, "login": ""}
    return {"status": 200, "login": str((data or {}).get("login") or "")}


def vcs_user_permission_status(provider: str, token: str, owner: str, repo: str,
                               login: str) -> dict:
    """归一化某用户权限 **并保留三态**：``{"state", "is_maintainer", "role", "access_level"}``。

    state（Issue #5464 复审 CS3-01）：
    - ``ok``     上游 200，权限数据有效；
    - ``denied`` 上游明确 401/403/404（离仓、令牌失效、仓库不可见）；
    - ``unknown`` 网络错误/无限流状态/方言不支持——瞬时故障，调用方不得据此删凭据。
    """
    # 复审 Finding-2：权限探针**只对 provider=gitcode / github 成立**。
    # gitee 与 gitcode 共用 gitee_v5 方言，但 get_member_permission_status 固定打 GitCode 的
    # API_BASE——拿 gitee 令牌去问 GitCode 必然 401/404，会把有效凭据判 denied 后误删；
    # 其它方言（gitlab 等）同理没有探针。因此按 **provider** 白名单，未支持的一律 unknown（保守不删）。
    _prov = (provider or "").strip().lower()
    from src.domains.mgmt.vcs import capabilities as _vcs_caps
    if not _vcs_caps.can_probe_permission(_prov):
        return {"state": "unknown", "is_maintainer": False, "role": "", "access_level": 0}
    from src.domains.mgmt.vcs.factory import resolve_provider
    _adapter = resolve_provider(_prov)
    if _adapter is not None and getattr(_adapter, "permission_probe_returns_role_dict", False):
        try:
            res = _adapter.get_collaborator_permission(token, owner, repo, login)
        except Exception as e:  # noqa: BLE001
            status = int(getattr(e, "status", 0) or getattr(e, "code", 0) or 0)
            if status in (401, 403, 404):
                return {"state": "denied", "is_maintainer": False, "role": "", "access_level": 0}
            return {"state": "unknown", "is_maintainer": False, "role": "", "access_level": 0}
        if not isinstance(res, dict):
            return {"state": "denied", "is_maintainer": False, "role": "", "access_level": 0}
        role = str(res.get("role") or "").lower()
        level = int(res.get("access_level") or 0)
        return {"state": "ok", "is_maintainer": role == "admin" or level >= 40,
                "role": role, "access_level": level}
    _wd = _dialect_of(provider)
    if _wd == "github_web":
        res = get_github_collaborator_permission_status(token, owner, repo, login)
        role = (res.get("role") or "").lower()
        if res.get("status") == 200:
            return {"state": "ok", "is_maintainer": role in ("admin", "maintain"),
                    "role": role, "access_level": 0}
        if res.get("status") in (401, 403, 404):
            return {"state": "denied", "is_maintainer": False, "role": "", "access_level": 0}
        return {"state": "unknown", "is_maintainer": False, "role": "", "access_level": 0}
    res = get_member_permission_status(token, owner, repo, login)
    data = res.get("data") or {}
    if res.get("status") == 200:
        try:
            lvl = int(data.get("access_level", 0) or 0)
        except (TypeError, ValueError):
            lvl = 0
        ok = lvl >= 40 or str(data.get("permission", "") or "").lower() == "admin"
        return {"state": "ok", "is_maintainer": ok,
                "role": str(data.get("role_name", "") or ""), "access_level": lvl}
    if res.get("status") in (401, 403, 404):
        return {"state": "denied", "is_maintainer": False, "role": "", "access_level": 0}
    return {"state": "unknown", "is_maintainer": False, "role": "", "access_level": 0}


# ── Issue #5472：仓库级 bot 凭据有效性校验 / 失效清理 ──────────────────────
# 「库里有令牌」不等于「机器人仍有仓库权限」。托管/修复托管/存量修复统一走
# 本校验；401/403/404 或权限不足判失效，由调用方清理并回落邀请流程。
_BOT_WRITE_ROLES = ("admin", "maintain", "push")
# <undecided: 数值 40 为临时工程占位（GitLab access_level 数字枚举未在官方 API
# 文档明示，存厂商文档缺口）；定案证据缺口见 docs/issue-5472/pending-values.md>
_BOT_WRITE_ACCESS_LEVEL = 40


def _bot_cred_result(state: str, reason: str, http_code: int = 0,
                     permission=None) -> dict:
    return {"usable": state == "valid", "state": state, "reason": reason,
            "http_code": int(http_code or 0), "permission": permission or {}}


def validate_repo_bot_credential(provider: str, token: str, owner: str,
                                 repo: str, bot_username: str = "") -> dict:
    """校验仓库级 bot 在该仓是否仍有可写权限（Issue #5472）。

    返回 ``{"usable": bool, "state": "valid"|"invalid"|"unknown",
    "reason": str, "http_code": int, "permission": dict}``。

    判据（与托管邀请口径一致）：
    - GitHub：GET /repos/{o}/{r} 的 ``permissions`` 含 admin/maintain/push；
    - Gitee 系（gitcode/gitee）：协作者权限 access_level >= 40（或 permission=admin）；
    - 401/403/404：明确失效（令牌被吊销 / 机器人已离仓 / 仓库不可见）；
    - 429/5xx/网络异常：``unknown``——不作失效结论，避免误删有效凭据。
    """
    if not token:
        return _bot_cred_result("invalid", "credential_missing")
    username = str(bot_username or "").strip()
    if not username:
        try:
            from src.domains.mgmt.vcs import create_provider
            info = create_provider(provider).verify_token(token) or {}
            username = str(info.get("login") or info.get("username") or "") if isinstance(info, dict) else ""
        except Exception as e:  # noqa: BLE001
            code = _extract_http_code(e)
            if code in (401, 403, 404):
                return _bot_cred_result("invalid", "credential_rejected", code)
            return _bot_cred_result("unknown", "identity_unverifiable", code)
        if not username:
            return _bot_cred_result("unknown", "identity_unverifiable")

    try:
        dialect = _dialect_of(provider)
    except Exception as e:  # noqa: BLE001
        log.warning(f"validate_repo_bot_credential: unknown provider {provider}: {e}")
        return _bot_cred_result("unknown", "provider_unknown")

    if dialect == "github_web":
        try:
            import urllib.parse as _up
            data = _github_req(
                "GET",
                f"{_GITHUB_API_BASE}/repos/{_up.quote(owner, safe='')}/{_up.quote(repo, safe='')}",
                token)
        except Exception as e:  # noqa: BLE001
            code = _extract_http_code(e)
            if code in (401, 403, 404):
                return _bot_cred_result("invalid", "credential_rejected", code)
            return _bot_cred_result("unknown", "upstream_unavailable", code)
        perms = (data.get("permissions") or {}) if isinstance(data, dict) else {}
        if any(bool(perms.get(k)) for k in _BOT_WRITE_ROLES):
            return _bot_cred_result("valid", "write_permission", permission=perms)
        return _bot_cred_result("invalid", "insufficient_permission", permission=perms)

    if dialect == "gitlab_v4":
        try:
            from src.domains.mgmt.vcs import create_provider
            perm = create_provider(provider).get_collaborator_permission(
                token, owner, repo, username)
        except Exception as e:  # noqa: BLE001
            code = _extract_http_code(e)
            # GitLab 已不再吞异常：4xx（令牌被吊销/机器人离仓/仓库不可见）= invalid，
            # 5xx/网络 = unknown（不清理有效凭据，Issue #5472 复审）。
            if code in (401, 403, 404):
                return _bot_cred_result("invalid", "credential_rejected", code)
            return _bot_cred_result("unknown", "upstream_unavailable", code)
        if not isinstance(perm, dict) or not perm:
            return _bot_cred_result("unknown", "permission_unverifiable")
        try:
            level = int(perm.get("access_level", 0) or 0)
        except (TypeError, ValueError):
            level = 0
        if level >= _BOT_WRITE_ACCESS_LEVEL or str(perm.get("permission", "")).lower() == "admin":
            return _bot_cred_result("valid", "write_permission", permission=perm)
        return _bot_cred_result("invalid", "insufficient_permission", permission=perm)

    # Gitee 系 v5：协作者权限接口
    try:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(provider)
        base = (getattr(card, "api_base", "") or API_BASE).rstrip("/")
    except Exception:
        base = API_BASE
    import urllib.parse as _up
    url = (f"{base}/repos/{_up.quote(owner, safe='')}/{_up.quote(repo, safe='')}"
           f"/collaborators/{_up.quote(username, safe='')}/permission")
    try:
        data = _req("GET", url, token) or {}
    except _RateLimitedError:
        return _bot_cred_result("unknown", "rate_limited", 429)
    except Exception as e:  # noqa: BLE001
        code = _extract_http_code(e)
        if code in (401, 403, 404):
            return _bot_cred_result("invalid", "credential_rejected", code)
        return _bot_cred_result("unknown", "upstream_unavailable", code)
    if not isinstance(data, dict):
        return _bot_cred_result("unknown", "permission_unverifiable")
    try:
        level = int(data.get("access_level", 0) or 0)
    except (TypeError, ValueError):
        level = 0
    if level >= _BOT_WRITE_ACCESS_LEVEL or str(data.get("permission", "")).lower() == "admin":
        return _bot_cred_result("valid", "write_permission", permission=data)
    return _bot_cred_result("invalid", "insufficient_permission", permission=data)


def revoke_bot_token_best_effort(provider: str, token: str) -> bool:
    """尽力撤销上游 bot 令牌（Issue #5472）；平台适配器无 revoke 能力时返回 False。

    平台 PAT 通常不允许第三方代撤销，本函数不阻断调用方：能撤就撤，不能撤由
    凭据行删除 + 审计记录兜底（令牌随即不再被平台读取）。
    """
    if not token:
        return False
    try:
        from src.domains.mgmt.vcs import create_provider
        _revoke = getattr(create_provider(provider), "revoke_token", None)
        return bool(_revoke(token)) if callable(_revoke) else False
    except Exception as e:  # noqa: BLE001
        log.warning(f"revoke_bot_token_best_effort failed provider={provider}: {e}")
        return False


# Issue #5472：仓库级凭据删除的单一实现（repo_manager / mgmt.public 共用口径）。
# 口径常量定义在域根（src.domains.mgmt），避免 public 反向依赖本模块私有符号。
from src.domains.mgmt import REPO_CRED_TYPES_ALL as _REPO_CRED_TYPES_ALL


def purge_repo_credential_types(repo_key: str, cred_types=_REPO_CRED_TYPES_ALL,
                                *, token: str = "", provider: str = "") -> dict:
    """删除指定类型的仓库级凭据行（单一实现），可选尽力撤销上游令牌。

    只做「删凭据行（+ 可选 revoke）」，不动 managed_repos 历史列；需要清 legacy
    列的调用方在拿到结果后自行处理。返回 ``{repo_key, provider, deleted, revoked}``。
    """
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    rk = to_repo_key(repo_key) or str(repo_key or "")
    prov = provider or (parse_repo_key(rk)[0] if rk else "")
    deleted: dict[str, int] = {}
    try:
        from src.domains.insight import public as _insight_public
        for ct in tuple(cred_types or ()):
            try:
                deleted[ct] = int(_insight_public.delete_repo_credential_value(rk, ct) or 0)
            except Exception as e:  # noqa: BLE001
                log.warning(f"purge_repo_credential_types: delete {ct} failed "
                            f"repo={rk}: {e}")
    except Exception as e:  # noqa: BLE001
        log.warning(f"purge_repo_credential_types: insight public unavailable "
                    f"repo={rk}: {e}")
    _revoked = revoke_bot_token_best_effort(prov, token) if token else False
    return {"repo_key": rk, "provider": prov, "deleted": deleted, "revoked": _revoked}


def invalidate_repo_bot_credentials(repo_key: str, provider: str = "",
                                    reason: str = "", token: str = "",
                                    *, cred_types=None, clear_webhook_columns: bool = True,
                                    clear_webhook_secret: bool = False,
                                    revoke_token: bool = True) -> dict:
    """删除失效的仓库级 bot/webhook 凭据并清 legacy 列（Issue #5472）。

    默认口径（托管/级联清理）：删 bot/webhook/workflows_write 行，清 bot 列与平台
    webhook **令牌**列，并按 ``revoke_token`` 尽力撤销令牌。

    Issue #7632：**默认不清 ``webhook_secret``**。凭据失效只说明「令牌不能再用」，
    不代表上游 hook 已删；密钥是入站验签唯一的恢复依据，清掉后即使 hook 还在，
    投递也全部验签失败（本案现场即此形态）。要清密钥必须显式传
    ``clear_webhook_secret=True``（如确认上游 hook 已删除的级联清理）。存量修复脚本调用
    ``invalidate_stale_bot_credential``（只删 bot 行、保留 webhook 凭据/密钥与平台
    webhook 列、不 revoke），避免破坏 path B 的验签链路与不可逆撤销 PAT。
    返回 ``{repo_key, deleted, revoked}``。
    """
    _ctypes = _REPO_CRED_TYPES_ALL if cred_types is None else tuple(cred_types or ())
    _purged = purge_repo_credential_types(
        repo_key, _ctypes, token=(token if revoke_token else ""), provider=provider)
    rk = _purged["repo_key"]
    prov = _purged["provider"]
    deleted = _purged["deleted"]
    _revoked = _purged["revoked"]

    try:
        import re as _re_col
        from src.domains.mgmt.user import db as _udb
        _db = _udb._mg_db
        _db_lock = _udb.db_lock
        _bot_col = ""
        _wh_col = ""
        try:
            from src.domains.mgmt.vcs import create_provider
            _prov_obj = create_provider(prov)
            _bot_col = _prov_obj.token_storage_field() or ""
            _wh_col = _prov_obj.webhook_token_field() or ""
        except Exception:
            pass
        _sets = ["bot_token_status=''"]
        if _bot_col and _re_col.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _bot_col):
            _sets.append(f"{_bot_col}=''")
        if clear_webhook_columns:
            # Issue #7632：令牌列与验签密钥分开——这里只清令牌列，
            # webhook_secret 仅由 clear_webhook_secret 显式清理。
            if _wh_col and _re_col.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _wh_col):
                _sets.append(f"{_wh_col}=''")
        if clear_webhook_secret:
            _sets.append("webhook_secret=''")
        with _db_lock:
            c = _db.cursor()
            c.execute(f"UPDATE managed_repos SET {', '.join(_sets)} WHERE repo_key=?", (rk,))
            _db.commit()
    except Exception as e:  # noqa: BLE001
        try:
            _db.rollback()
        except Exception:
            pass
        log.warning(f"invalidate_repo_bot_credentials: clear legacy columns failed "
                    f"repo={rk}: {e}")

    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("repo_bot_credential_invalidated", detail={
            "repo_key": rk, "provider": prov, "reason": reason or "",
            "deleted": deleted, "token_revoked": _revoked,
            "cred_types": list(_ctypes),
            "webhook_columns_cleared": bool(clear_webhook_columns),
            "webhook_secret_cleared": bool(clear_webhook_secret),
        })
    except Exception as e:  # noqa: BLE001
        log.warning(f"invalidate_repo_bot_credentials: audit failed repo={rk}: {e}")
    return {"repo_key": rk, "deleted": deleted, "revoked": _revoked}


def invalidate_stale_bot_credential(repo_key: str, provider: str = "",
                                    reason: str = "", token: str = "") -> dict:
    """存量修复专用：只删 rc bot 行，保留 webhook 凭据/密钥与平台 webhook 列，不 revoke。

    ``scripts/repair_stale_repo_credentials.py --execute`` 必须走本入口：path B
    （github/gitlab/无全局 bot 的 gitee）验签依赖 ``webhook_secret``，清空会让
    webhook 判 unmanaged 404；同时 GitLab PAT 撤销不可逆，存量修复不默认撤销。
    """
    return invalidate_repo_bot_credentials(
        repo_key, provider, reason=reason, token=token,
        cred_types=("bot",), clear_webhook_columns=False, revoke_token=False)



def vcs_user_permission(provider: str, token: str, owner: str, repo: str, login: str) -> dict:
    """归一化某用户在该仓库的权限：{is_maintainer, role, access_level}（方言分派）。"""
    _wd = _dialect_of(provider)
    if _wd == "github_web":
        role = (get_github_collaborator_permission(token, owner, repo, login) or "").lower()
        return {"is_maintainer": role in ("admin", "maintain"), "role": role, "access_level": 0}
    data = get_member_permission(token, owner, repo, login) or {}
    try:
        lvl = int(data.get("access_level", 0) or 0)
    except (TypeError, ValueError):
        lvl = 0
    ok = lvl >= 40 or str(data.get("permission", "") or "").lower() == "admin"
    return {"is_maintainer": ok, "role": str(data.get("role_name", "") or ""), "access_level": lvl}


def invite_bot_collaborator(provider: str, api_token: str, bot_token: str,
                            owner: str, repo: str, bot_username: str) -> bool:
    """邀请 bot 为协作者并接受邀请（方言分派：permission 值 + accept 家族）。"""
    _wd = _dialect_of(provider)
    _add, _ = get_collaborator_funcs(provider)
    _perm = _INVITE_PERMISSION.get(_wd, "push")
    try:
        _res = _add(api_token, owner, repo, bot_username, _perm)
    except TypeError:
        _res = _add(api_token, owner, repo, bot_username)
    ok = _res[0] if isinstance(_res, tuple) else bool(_res)
    if not ok:
        return False
    _accept_name = _ACCEPT_NAMES.get(_wd)
    if _accept_name is not None:
        try:
            globals()[_accept_name](bot_token, owner, repo)
        except Exception as _ae:
            log.warning(f"invite_bot_collaborator: accept failed ({provider}): {_ae}")
    return True
