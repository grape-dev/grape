
import json

SERVICE_BASE_ENV_KEYS = {
    "vcs": "GRAPE_VCS_BASE_URL",
    "issue": "GRAPE_ISSUE_BASE_URL",
    "a2a": "GRAPE_A2A_BASE_URL",
}

# Which Grape base each service follows when a local worker rewrites env.
# Business services stay on the effective business base; A2A is the runtime
# plane and follows the local runtime base. Keeping this policy beside the
# env-key registry avoids duplicating the service vocabulary in engine/agent.
SERVICE_BASE_FOLLOW = {
    "vcs": "business",
    "issue": "business",
    "a2a": "runtime",
}

SERVICE_ENDPOINT_PREFIXES = (
    ("/api/a2a", "a2a"),
    ("/api/git-repo", "vcs"),
    ("/api/issues", "issue"),
)


def service_for_endpoint(endpoint: str) -> str:
    path = (endpoint or "").split("?", 1)[0]
    for prefix, service in SERVICE_ENDPOINT_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return service
    return ""


def format_base_url_candidates(endpoint: str = "", runtime_id: int = 0) -> str:
    from src.kernel.prompt_builder import resolve_service_base_env

    env = resolve_service_base_env(runtime_id)
    try:
        sources = json.loads(env.get("GRAPE_BASE_URL_SOURCES") or "{}")
    except Exception:
        sources = {}
    service = service_for_endpoint(endpoint)
    services = [service] if service else list(SERVICE_BASE_ENV_KEYS)
    lines = []
    for svc in services:
        key = SERVICE_BASE_ENV_KEYS[svc]
        lines.append(f"{key}={env.get(key, '')} (source={sources.get(svc, '')})")
    return ("候选 base_url: " + "；".join(lines) +
            "；base_url 不可达或端点返回 404/405 时请显式指定 --base-url，"
            "命令将以非 0 退出码返回")