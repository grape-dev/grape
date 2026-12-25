from src.kernel.config import log
from src.kernel.agent_roles import ENTRY_ROLE, role_to_legacy
from src.domains.runtime.vcs.event_types import (
    ALL_ISSUE_EVENTS, ALL_PR_EVENTS,
    ISSUE_OPENED, ISSUE_CLOSED, ISSUE_REOPENED, ISSUE_ASSIGNED,
    PR_CLOSED, PUSH, BUILD_START, BUILD_FAILURE, DEPLOY_START, DEPLOY_FINISH,
    RELEASE_CREATED, TAG_CREATED,
)

ISSUE_EVENT_TYPES = ALL_ISSUE_EVENTS
PR_EVENT_TYPES = ALL_PR_EVENTS

NON_ROUTABLE_EVENTS = {ISSUE_CLOSED, ISSUE_REOPENED, ISSUE_ASSIGNED, PR_CLOSED, PUSH}

PR_DEFAULT_AGENT = ""

NON_ISSUE_EVENT_ROUTE = {
    "vod_signal": "vod",
    RELEASE_CREATED: "sre",
    TAG_CREATED: "sre",
    BUILD_START: "sre",
    BUILD_FAILURE: "sre",
    DEPLOY_START: "sre",
    "deploy_failure": "sre",
    DEPLOY_FINISH: "sre",
    "onboarding_exp": "vod",
    "onboarding_explore": "vod",
    "onboarding_issue": "vod",
}


def get_domain_agent(event_type: str) -> str:
    if event_type == ISSUE_OPENED:
        return role_to_legacy(ENTRY_ROLE)
    if event_type in NON_ROUTABLE_EVENTS:
        return ""
    if event_type in ISSUE_EVENT_TYPES:
        return "issue"
    if event_type in PR_EVENT_TYPES:
        return PR_DEFAULT_AGENT
    return NON_ISSUE_EVENT_ROUTE.get(event_type, "")


def get_agent_skill_map() -> dict[str, str]:
    result = {}
    for evt in ISSUE_EVENT_TYPES - {ISSUE_OPENED}:
        if evt not in NON_ROUTABLE_EVENTS:
            result[evt] = "issue"
    result[ISSUE_OPENED] = role_to_legacy(ENTRY_ROLE)
    for evt in PR_EVENT_TYPES:
        if evt not in NON_ROUTABLE_EVENTS:
            result[evt] = PR_DEFAULT_AGENT
    for evt, agent in NON_ISSUE_EVENT_ROUTE.items():
        result[evt] = agent
    return result
