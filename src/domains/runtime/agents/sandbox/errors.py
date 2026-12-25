

class SandboxUnavailableError(Exception):
    pass


class SandboxProviderConfigError(SandboxUnavailableError):

    def __init__(self, message: str = "", *, provider_id: str = "",
                 template_id: str = "", engine_type: str = ""):
        super().__init__(message)
        self.provider_id = str(provider_id or "")
        self.template_id = str(template_id or "")
        self.engine_type = str(engine_type or "")


class SandboxProviderUnavailable(SandboxUnavailableError):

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
