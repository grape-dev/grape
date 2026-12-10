from abc import ABC, abstractmethod


class IMChannel(ABC):
    name = ""
    display_name = ""

    @abstractmethod
    def send_message(self, target: str, text: str, msg_type: str = "text") -> bool:
        ...

    @abstractmethod
    def send_card(self, target: str, title: str, content: str, actions: list = None) -> bool:
        ...

    @abstractmethod
    def get_channel_info(self) -> dict:
        ...

    def validate_config(self, config: dict) -> tuple[bool, str]:
        return True, ""
