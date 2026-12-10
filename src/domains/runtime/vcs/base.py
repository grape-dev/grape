import json


class VcsBackend:
    name = ""
    webhook_path = ""
    event_header_key = ""

    def normalize(self, raw, event_header) -> dict:
        raise NotImplementedError

    def is_raw_bytes(self, raw) -> bool:
        return isinstance(raw, bytes)

    def decode_payload(self, raw) -> dict:
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", errors="replace")
            if "\ufffd" in text:
                try:
                    text = raw.decode("gbk")
                except Exception:
                    text = raw.decode("utf-8", errors="replace")
            return json.loads(text)
        elif isinstance(raw, str):
            return json.loads(raw)
        return raw
