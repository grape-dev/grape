"""owner 段 → 账号事实（id/type/是否本仓属主），供出站 owner 守卫判账号归属（Issue #7136）。

为什么必须读上游事实：平台 bot 的登记名在保存 bot token 时由 `verify_token().login`
派生（`src/domains/mgmt/admin/config_store.py` 写 `bot_username = login`），所以
「登记 bot 名 == bot 凭据 login」是**恒真**条件，不含任何 bot 事实。把它当判据，
等价于「owner 名 == 平台 bot 账号名就拒绝」——个人 PAT 被配成平台 bot token 时
（此时平台 bot 账号就是属主本人）真实属主必被拦。

本模块只回答事实，不做拦截判断（判据在 `src/kernel/repo_key.py`）：
- 仓库元数据 `GET /repos/{owner}/{repo}` 可读 → 该仓库确实在这个 owner 名下
  （`owns_repo=True`，`id` 取响应里的 `owner.id`，缺 `owner` 时回落 `namespace.id`）；
- 干净 404 → 该 owner 名下没有这个仓库（`owns_repo=False`），此时才回落
  `GET /users/{owner}` 取账号 id/type——只为让调用方能在「owner 段就是平台 bot 账号」时
  给出可执行的 400，而不是把拼错的仓名也算成 bot 误拦；
- 其余（无凭据 / 鉴权失败 / 5xx / 网络）→ `None`：不可判定，调用方 fail-open。

探测用的凭据是**平台全局 bot token**：守卫位于请求主路径、先于仓库级凭据解析，
这是此处唯一可用的平台凭据。取不到即 `None`（不猜）。日志只记 provider/owner/repo
与异常类型，凭据值不入日志。
"""
from __future__ import annotations

from src.kernel.config import log

# 单次上游探测超时（秒）：与 `managed_repo_metadata` 的仓库元数据探测同口径
# （2026-11 批量实测正常响应 <1s，留 3 倍抖动余量）。
PROBE_TIMEOUT_SECONDS = 5


def _owner_fact_from_repo_info(info: dict, provider: str = "") -> "tuple[str, str]":
    """仓库元数据 → (owner 账号 id, 账号 type)。

    键选择按平台方言：GitLab 的仓库归属是 `namespace`（组项目时 `owner` 是创建者个人
    账号），其余平台取 `owner`。方言键缺席时回落另一处，仍缺席按空串返回，调用方据
    `owns_repo` 放行，不因缺 id 把事实降级成「不可判定」。该 id 目前只作事实记录、
    不参与归属判定（`owns_repo=True` 已在 `src/kernel/repo_key.py` 先放行）。
    """
    if not isinstance(info, dict):
        return "", ""
    _keys = ("namespace", "owner") if str(provider or "").strip().lower().startswith("gitlab") \
        else ("owner", "namespace")
    raw = {}
    for _k in _keys:
        _v = info.get(_k)
        if isinstance(_v, dict) and _v:
            raw = _v
            break
    if not isinstance(raw, dict):
        return "", ""
    oid = str(raw.get("id") or "").strip()
    otype = str(raw.get("type") or raw.get("kind") or "").strip().lower()
    return oid, otype


def _user_fact(user: dict) -> "tuple[str, str]":
    """`GET /users/{owner}` → (账号 id, 账号 type)。`bot` 标记归一成 bot 类型。"""
    if not isinstance(user, dict):
        return "", ""
    uid = str(user.get("id") or "").strip()
    utype = str(user.get("type") or user.get("kind") or "").strip().lower()
    if not utype and user.get("bot") is True:
        utype = "bot"
    return uid, utype


def resolve_owner_account(provider: str, owner: str, repo: str = "",
                          token: str = "") -> "dict | None":
    """owner 段的账号事实；不可判定返回 None（调用方 fail-open）。

    返回 ``{username, id, type, owns_repo, source}``：
    - ``source="repo_metadata"``：仓库元数据可读，``owns_repo=True``；
    - ``source="user_endpoint"``：仓库 404 后由账号接口给出 id/type，``owns_repo=False``。

    ``id`` 为空表示上游没给 id（事实不足），不是「id 为 0」。
    """
    _provider = str(provider or "").strip()
    _owner = str(owner or "").strip()
    _repo = str(repo or "").strip()
    if not _provider or not _owner or not _repo:
        # 漏传任一段都按不可判定放行；留痕，否则「调用方少传 repo」与「上游查不到」
        # 同形，守卫静默失效且不可归因。
        log.debug(f"owner account fact: missing required segment "
                  f"(provider={_provider!r} owner={_owner!r} repo={_repo!r}) -> fail-open")
        return None
    _token = str(token or "")
    if not _token:
        try:
            from src.domains.mgmt.user.db import get_global_bot_token_for

            _token = get_global_bot_token_for(_provider) or ""
        except Exception as e:  # noqa: BLE001 - 取凭据失败按「无凭据」不可判定
            log.debug(f"owner account fact: bot token lookup failed "
                      f"(provider={_provider} owner={_owner} repo={_repo}): "
                      f"{type(e).__name__}: {e}")
            return None
    if not _token:
        log.debug(f"owner account fact: no bot token configured "
                  f"(provider={_provider} owner={_owner} repo={_repo})")
        return None
    try:
        from src.domains.runtime.public import VcsApiClient

        client = VcsApiClient(_provider, _token, _owner, _repo)
    except Exception as e:  # noqa: BLE001 - 客户端装配失败按不可判定
        log.debug(f"owner account fact: client build failed "
                  f"(provider={_provider} owner={_owner} repo={_repo}): "
                  f"{type(e).__name__}: {e}")
        return None
    try:
        info = client.get_repo_info(timeout=PROBE_TIMEOUT_SECONDS) or {}
    except Exception as e:  # noqa: BLE001 - 上游异常不可判定（fail-open）
        log.debug(f"owner account fact: repo metadata probe failed "
                  f"(provider={_provider} owner={_owner} repo={_repo}): "
                  f"{type(e).__name__}: {e}")
        return None
    if not isinstance(info, dict):
        log.debug(f"owner account fact: unexpected repo metadata payload "
                  f"(provider={_provider} owner={_owner} repo={_repo} "
                  f"type={type(info).__name__})")
        return None
    if not str(info.get("error") or "").strip():
        oid, otype = _owner_fact_from_repo_info(info, _provider)
        return {"username": _owner, "id": oid, "type": otype,
                "owns_repo": True, "source": "repo_metadata"}
    if info.get("status_code") != 404:
        # 鉴权失败/5xx/无卡：仓库归属无法确认，不得据此把 owner 判成 bot。
        log.debug(f"owner account fact: repo metadata unavailable "
                  f"(provider={_provider} owner={_owner} repo={_repo} "
                  f"error={str(info.get('error') or '')[:120]!r})")
        return None
    try:
        user = client.get_user(_owner, timeout=PROBE_TIMEOUT_SECONDS) or {}
    except Exception as e:  # noqa: BLE001 - 账号接口异常 → id 事实缺失（fail-open）
        log.debug(f"owner account fact: account endpoint probe failed "
                  f"(provider={_provider} owner={_owner}): {type(e).__name__}: {e}")
        return {"username": _owner, "id": "", "type": "",
                "owns_repo": False, "source": "user_endpoint"}
    if not isinstance(user, dict) or str(user.get("error") or "").strip():
        _err = str(user.get("error") or "")[:120] if isinstance(user, dict) else ""
        log.debug(f"owner account fact: account endpoint returned no identity "
                  f"(provider={_provider} owner={_owner} error={_err!r})")
        return {"username": _owner, "id": "", "type": "",
                "owns_repo": False, "source": "user_endpoint"}
    uid, utype = _user_fact(user)
    return {"username": _owner, "id": uid, "type": utype,
            "owns_repo": False, "source": "user_endpoint"}