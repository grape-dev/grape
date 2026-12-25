

class PluginRunnerError(Exception):
    pass


class ManifestError(PluginRunnerError):
    pass


class UnknownCommand(PluginRunnerError):
    pass


class EngineNotSupported(PluginRunnerError):
    pass


class MissingCredential(PluginRunnerError):
    pass


class VenvError(PluginRunnerError):
    pass


class TransportError(PluginRunnerError):
    pass


class CallTimeout(PluginRunnerError):
    pass
