
import os

from .base import AgentRuntime

class HwcloudRuntime(AgentRuntime):

    name = "hwcloud"
    binary = "hwcloud"
    prompt_via_stdin = False

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        args = ["serve", "--acp"]
        return args

    def get_env(self, account: str = "", user_id: str = "") -> dict:
        from src.domains.runtime.agents.hwcloud_acp import HwcloudACPBackend
        return HwcloudACPBackend().get_env(account=account, user_id=user_id)

    def acp_backend(self):
        from src.domains.runtime.agents.hwcloud_acp import HwcloudACPBackend
        return HwcloudACPBackend()

