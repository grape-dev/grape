"""托管状态（`managed_repos.host_status`）的取值域与投影——单一来源。

为什么集中在一处
----------------
`host_status` 由多个写入方生产（托管流程、webhook 对齐、探活、设置页补绑），
又被多个读取方消费（仓库列表、托管列表、设置页、补绑出参）。历史上每个消费面
各自解释这串字符串，于是同一托管行在不同页面上给出互相矛盾的结论：

* 半截托管被说成「未托管」；
* 凭据齐备但流程标记残留的行被说成「半截托管」（列表亮 `!`，工作台说「Webhook 正常」）；
* 「需管理员授权」被压平成「去补凭据」，用户按提示补也补不上。

所以取值域在这里一次性分类，消费面只调 :func:`compose`，不再各自枚举字面量。
写入方新增标记必须登记到下面四类之一，否则「未分类」——单元测试会拿仓库里的
写入方取值去比对这张表，漏登记即红。

四类取值（外加两类不落库的取值）
--------------------------------
``TERMINAL``
    终态：下一步动作各不相同（换管理员账号重托管 / 换新地址 / 由所有者解除 /
    重新绑定凭据），永远优先，不被任何其它状态压平。

``SPECIFIC_MISSING``
    说得清「缺哪一项」的缺项标记。凭据不齐备时原样下发——比泛化的
    ``credential_missing`` 更能指路。

``FLOW_MARKERS``
    托管流程「停在半路」留下的标记，只说明当时某一步失败，说不清现在缺什么。
    凭据事实齐备时它们是残留，按「完整」下发；不齐备时收成 ``credential_missing``。

``REBUILD_HINTS``
    下一步动作是**重建 webhook** 而不是补凭据的标记（地址漂移 / 验签密钥不一致）。
    这两种既不是终态也不能收成「补凭据」，原样下发。
"""

#: 终态（下一步动作各不相同，不能被压平）。
TERMINAL = ("admin_required", "repo_moved", "repo_deleted", "credential_denied")

#: 说得清缺哪一项的缺项标记（凭据不齐备时原样下发）。
SPECIFIC_MISSING = ("webhook_missing", "bot_missing")

#: 流程停在半路的标记（齐备即残留；不齐备则收成 credential_missing）。
FLOW_MARKERS = ("webhook_pending", "partial")

#: 下一步要重建 webhook 的标记（不是终态，也不是「补凭据」）。
REBUILD_HINTS = ("webhook_stale", "webhook_mismatch")

#: 泛化缺项（既可能是写入方落的，也可能是投影自己产出的）。
CREDENTIAL_MISSING = "credential_missing"

#: 实测推送凭据失效态（由 ``apply_credential_health`` 叠加，见下）。
CREDENTIAL_EXPIRED = "credential_expired"
CREDENTIAL_DENIED_HEALTH = "credential_denied"

#: 「判定不可用」的出参值——只在错误响应里出现（例如解绑前置检查 502），不落库。
#: 单独一类是为了让写入方扫描放行它，同时提醒读取方：它不代表任何托管结论。
INDETERMINATE = ("unknown",)

#: 全部已知取值（空串表示完整）。
KNOWN = frozenset(
    ("", CREDENTIAL_MISSING, CREDENTIAL_EXPIRED)
    + TERMINAL + SPECIFIC_MISSING + FLOW_MARKERS + REBUILD_HINTS + INDETERMINATE
)


def compose(credential_complete, raw_status: str) -> str:
    """凭据事实 + 原始托管诊断 → 对外下发的 ``host_status``。

    :param credential_complete: ``True`` 齐备 / ``False`` 不齐备 / ``None`` 判定不可用
        （读库失败）——不可用时**不改写**原始诊断，避免把未知当已知。
    :param raw_status: 库里存的 ``host_status``。

    顺序即优先级：终态 > 判定不可用 > 缺项/流程标记 > 完整。
    """
    raw = str(raw_status or "")
    if raw in TERMINAL:
        return raw
    if credential_complete is None:
        return raw
    if raw in REBUILD_HINTS:
        # 地址漂移 / 验签密钥不一致：下一步是重建 hook，不是补凭据，两侧都要指出来。
        return raw
    if not credential_complete:
        # 说得清缺什么的标记保留；其余（流程标记、泛化缺项）统一收成补凭据。
        # 重建类标记在上面的 REBUILD_HINTS 分支已提前返回，走不到这里。
        if raw in SPECIFIC_MISSING:
            return raw
        return CREDENTIAL_MISSING
    # 凭据齐备：流程标记与泛化缺项都是残留，按完整下发。
    if raw in FLOW_MARKERS or raw == CREDENTIAL_MISSING:
        return ""
    return raw

def apply_credential_health(composed: str, health_val: str) -> str:
    """叠加实测推送凭据健康态——真实使用失败优先于旧的托管诊断。

    :param composed: :func:`compose` 的输出。
    :param health_val: ``push_credential_health`` 字段（``expired`` / ``denied`` / 空）。

    列表、托管列表、设置页三处必须走同一个函数，否则同一行在不同接口给出不同答案
    （观察项：设置页曾只做 compose，列表还叠了健康态）。
    """
    if health_val == "expired":
        return CREDENTIAL_EXPIRED
    if health_val == "denied":
        return CREDENTIAL_DENIED_HEALTH
    return composed
