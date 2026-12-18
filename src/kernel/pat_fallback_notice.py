"""Issue #7347：403 兜底成功后的「用户可见提示」通道（只服务 chat 读评论这一条链路）。

背景：平台取用户令牌坚持「凭据域 PAT 优先 → 登录域 OAuth 兜底」。用户手工建的 PAT 可能
只带身份、没有仓库作用域——``GET /user`` 200、``GET /user/repos`` 200，但读仓库内容一律
403（与匿名请求逐字一致）。这类 403 在传输层用同账号 OAuth 重试即可救回，但**救回等于把
"你这条 PAT 是坏的"藏起来**：用户永远不知道要去修，平台永远替他兜。

本模块只做一件事：把「本次用了备用凭据」这件事从传输层带到响应里，供 chat agent 原样
转述。设计约束（评审拍板，见 issue 方案定稿）：

* **不猜、不探测**：结论只来自真实发生过的兜底，不在配置期做权限推断；
* **提示一次**：同一「用户 + 仓库」在 TTL 内只提示一次，避免每次读仓都刷；
* **零契约影响**：字段缺省不出现，按 key 取值的调用方不受影响；
* **不落库**：进程内记忆，重启即忘（提示丢一次比新增表/迁移更划算）。

实现用 contextvar 而不是模块级全局：一次请求一个值，并发请求互不串味。
"""
from __future__ import annotations

import threading
import time
from contextvars import ContextVar

#: 同一「用户 + 仓库」的最短提示间隔（秒）。10 分钟：一次会话里不会重复念，隔天又提醒一次。
NOTICE_TTL_SECONDS = 600.0

#: 提示语由服务端定稿——agent 只需原样转述，不要再改写成「机器人令牌」之类的错误归因。
NOTICE_RECOVERY_TEXT = ("本次使用你的登录授权读取；你配置的 PAT 缺少该仓库的读权限，"
                        "建议重建带仓库权限的 PAT 或重新绑定登录授权。")

_current: ContextVar[dict | None] = ContextVar("grape_pat_fallback_notice", default=None)
_seen: dict[str, float] = {}
_lock = threading.Lock()
#: 去重表硬上界，取值 <undecided: 需要「同时在线的 用户×仓库 去重键」基数测量>
#: （登记见 docs/issue-7347/pending-values.md）。它只决定极端情况下先淘汰谁，
#: 不改变「TTL 内不重复」的语义，也不改变内存方向的正确性（恒定有界）。
_SEEN_MAX = 5000


def reset_notice() -> None:
    """请求入口清空（线程/上下文复用时防止上一请求的提示泄漏到下一请求）。"""
    _current.set(None)


def record_notice(user_id) -> None:
    """兜底成功时由传输层调用：只记「谁」，仓库/平台由端点按自己的 owner/repo 补全。"""
    _current.set({"user_id": str(user_id or "")})


def _prune(now: float) -> None:
    """先清过期，再按最旧淘汰——保证字典有硬上界。

    只清过期项是不够的：TTL 窗口内活跃键超过上限时一个都删不掉，记忆会无界增长。
    淘汰最旧只影响「谁先被重新提醒」，不改变「TTL 内不重复」的语义。
    """
    if len(_seen) <= _SEEN_MAX:
        return
    for key, ts in list(_seen.items()):
        if now - ts >= NOTICE_TTL_SECONDS:
            _seen.pop(key, None)
    # 头部即最久未提醒的键：``take_notice`` 刷新键时会先删再插，位置随最近一次提醒后移，
    # 所以按插入顺序从头弹出 = 真正的 LRU 淘汰，且不必在锁内对整表排序。
    while len(_seen) > _SEEN_MAX:
        _seen.pop(next(iter(_seen)), None)


def take_notice(user_id, provider: str, repo_key: str) -> dict | None:
    """取出一次性提示（无兜底 / TTL 内已提示过 → None）。

    返回字段与 403 失败体的归因字段同名同义，agent 不需要记两套：
    ``credential_source``（本次请求原本用的凭据域）、``credential_used``（实际生效的凭据域）、
    ``provider``、``repo_key``、``recovery``（给人看的一句话）。
    """
    pending = _current.get()
    if not pending:
        return None
    _current.set(None)
    uid = str(user_id or pending.get("user_id") or "")
    key = f"{uid}|{provider}|{repo_key}"
    now = time.monotonic()
    with _lock:
        last = _seen.get(key)
        if last is not None and now - last < NOTICE_TTL_SECONDS:
            return None
        # 先删再插：刷新过的键要移到末尾，否则它停在头部会在下次淘汰时被先弹出，
        # 于是 TTL 内又提醒一次（#7347 架构审查观察项）。
        _seen.pop(key, None)
        _seen[key] = now
        _prune(now)
    return {
        "credential_source": "user",
        "credential_used": "oauth",
        "provider": provider,
        "repo_key": repo_key,
        "recovery": NOTICE_RECOVERY_TEXT,
    }


def _clear_seen_for_tests() -> None:
    """仅测试用：清空去重记忆。"""
    with _lock:
        _seen.clear()
    _current.set(None)
