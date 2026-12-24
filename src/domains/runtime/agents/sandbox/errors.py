

class SandboxUnavailableError(Exception):
    pass


class SandboxProviderConfigError(SandboxUnavailableError):
    """provider 侧配置不可调度（模板缺失/停用/绑定停用）。

    与「任务本身配置错误」区分：这类失败是 provider 作用域的，任务换一个
    健康引擎可以继续，不得直接把任务判死（Issue #24 次 provider 拖垮任务）。
    """

    def __init__(self, message: str = "", *, provider_id: str = "",
                 template_id: str = "", engine_type: str = ""):
        super().__init__(message)
        self.provider_id = str(provider_id or "")
        self.template_id = str(template_id or "")
        self.engine_type = str(engine_type or "")


class SandboxProviderUnavailable(SandboxUnavailableError):
    """任务已绑定云 provider，但该 provider 不可用（fail-closed）。

    语义：任务带 provider 锚（provider_id / platform / sandbox_provider）时，
    云 provider 未注册、未配置、health 失败，或 endpoint 被 EndpointGuard 拒绝，
    都必须显式失败——绝不静默回落 worker 本机 bwrap（那会让隔离、egress 策略
    与配额全部失效）。``code`` 稳定为 ``provider_unavailable``；``reason``
    细分根因（not_in_registry / not_configured / health_failed / unavailable /
    endpoint_rejected:<endpoint_code>）。
    """

    code = "provider_unavailable"

    def __init__(self, message: str = "", *, provider_id: str = "",
                 platform: str = "", reason: str = "",
                 endpoint_code: str = ""):
        super().__init__(message)
        self.provider_id = str(provider_id or "")
        self.platform = str(platform or "")
        self.reason = str(reason or "")
        self.endpoint_code = str(endpoint_code or "")


class NetworkStartupError(Exception):
    pass
