from __future__ import annotations

from typing import Any, NoReturn

from src.domains.contracts.remote.http_client import ServiceHttpClient
from src.domains.contracts.mgmt_service import MgmtService



def _raise_keyring_remote_unavailable(msg: str) -> NoReturn:
    from src.kernel.security_keyring_store import SecurityKeyringRemoteUnavailable
    raise SecurityKeyringRemoteUnavailable(msg)

class MgmtServiceRemote(MgmtService):

    def __init__(self):
        self.client = ServiceHttpClient("mgmt", base_url="${GRAPE_MGMT_URL}")

    def context_ingest_webhook(self, repo_key: str, provider: str, event_header: str,
                               payload: dict, delivery_id: str = "") -> str:
        res = self.client.post("/internal/xwrite/apply", json_data={
            "action": "context_webhook_ingest",
            "idempotency_key": f"context-webhook:{delivery_id}",
            "payload": {
                "repo_key": repo_key, "provider": provider, "event_header": event_header,
                "payload": payload, "delivery_id": delivery_id,
            },
        })
        return str(((res or {}).get("result") or {}).get("delivery_id") or "")

    def get_repo_webhook_config(self, repo_key: str) -> dict:
        return self.client.get(f"/internal/repos/{repo_key}/webhook-config")

    def authz_check(self, payload: dict) -> dict:
        return self.client.post("/internal/authz/check", json_data=payload)

    def get_agent_session(self, repo_key: str, agent_type: str) -> dict:
        return self.client.get(f"/internal/sessions/{repo_key}/{agent_type}")

    def get_scene_config(self, repo_key: str) -> list:
        return self.client.get(f"/internal/scenes/{repo_key}")

    def get_scene_pool_engine_ids(self, scene_id: str) -> list:
        return self.client.get(f"/internal/scenes/{scene_id}/engine-ids")

    def resolve_registered_scene_id(self, scene_id: str, repo_key: str = "") -> str:
        res = self.client.get(f"/internal/scene-resolve/{scene_id}",
                              params={"repo_key": repo_key}) or {}
        return str((res or {}).get("scene_id") or "")

    def get_repo_scene(self, repo_key: str) -> str:
        res = self.client.get(f"/internal/repos/{repo_key}/scene-id") or {}
        return str((res or {}).get("scene_id") or "")

    def get_default_fallback_scene(self, repo_key: str) -> str:
        res = self.client.get(f"/internal/repos/{repo_key}/scene-id") or {}
        return str((res or {}).get("fallback") or "")

    def trusted_proxies(self) -> list:
        res = self.client.get("/internal/trusted-proxies") or {}
        return list((res or {}).get("items") or [])

    def resolve_client_ip(self, peer: str, forwarded_for: str = "",
                          proxy_mark: str = "") -> str:
        res = self.client.post("/internal/client-ip", json_data={
            "peer": peer or "", "forwarded_for": forwarded_for or "",
            "proxy_mark": proxy_mark or ""}) or {}
        return str((res or {}).get("ip") or "")

    def repo_org_id(self, repo_key: str) -> str:
        res = self.client.get(f"/internal/repos/{repo_key}/org-id") or {}
        return str((res or {}).get("org_id") or "")

    def is_org_personal(self, org_id: int) -> bool:
        res = self.client.get(f"/internal/orgs/{int(org_id)}/personal") or {}
        return bool((res or {}).get("personal"))

    def verify_session_token(self, token_hash: str) -> dict:
        return self.client.post("/internal/tokens/verify", {"token_hash": token_hash})

    def get_bot_config(self, repo_key: str) -> dict:
        return self.client.get(f"/internal/repos/{repo_key}/bot-config")

    def get_skill(self, skill_id: str) -> Any:
        return self.client.get(f"/internal/skills/{skill_id}")



    def get_repo_bundle(self, repo_key: str) -> dict:
        return self.client.get(f"/internal/repos/{repo_key}")

    def get_account(self, account_id: str) -> dict:
        return self.client.get(f"/internal/accounts/{account_id}")

    def get_knowledge(self, knowledge_id: int) -> dict:
        return self.client.get(f"/internal/knowledge/{int(knowledge_id)}")

    def get_user_mapping_batch(self, keys: list) -> list:
        return self.client.post("/internal/user-mapping", json_data={"keys": list(keys or [])})


    def get_repo_platform_cards(self, enabled_only: bool = True) -> list:
        return self.client.get("/internal/platform-cards",
                               params={"enabled_only": "1" if enabled_only else "0"}) or []


    def get_security_keyring_raw(self) -> dict:
        _raise_keyring_remote_unavailable(
            "security_keyring read requires the mgmt Local provider; "
            "remote mgmt contract is not enabled for keyring access")

    def save_security_keyring_raw(self, raw: str) -> str:
        _raise_keyring_remote_unavailable(
            "security_keyring write requires the mgmt Local provider; "
            "remote mgmt contract is not enabled for keyring writes")

    def ensure_security_keyring_table(self) -> None:
        _raise_keyring_remote_unavailable(
            "security_keyring DDL requires the mgmt Local provider")

    def verify_security_keyring_table(self) -> bool:
        _raise_keyring_remote_unavailable(
            "security_keyring table check requires the mgmt Local provider")

