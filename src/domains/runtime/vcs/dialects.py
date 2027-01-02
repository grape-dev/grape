from __future__ import annotations

import base64 as _b64
import hashlib
import hmac as _hmac

from .base import VcsBackend
from .event_types import (
    ISSUE_OPENED, ISSUE_UPDATED, ISSUE_CLOSED, ISSUE_REOPENED,
    ISSUE_ASSIGNED, ISSUE_LABELED, ISSUE_COMMENT,
    PR_OPENED, PR_UPDATED, PR_CLOSED, PR_MERGED, PR_COMMENT, PR_REVIEW,
    PUSH, TAG_CREATED,
)


def _first(payload: dict, *keys, default=""):
    for k in keys:
        v = payload.get(k)
        if v:
            return v
    return default


def _pick_str(obj, *keys):
    if not isinstance(obj, dict):
        return ""
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def normalize_pull_identity(dialect: str, detail: dict) -> dict:
    obj = detail if isinstance(detail, dict) else {}
    head = obj.get("head") if isinstance(obj.get("head"), dict) else {}
    base = obj.get("base") if isinstance(obj.get("base"), dict) else {}
    if str(dialect or "").lower() == "gitlab":
        diff_refs = obj.get("diff_refs") if isinstance(obj.get("diff_refs"), dict) else {}
        source = (_pick_str(obj, "source_branch", "head_ref")
                  or _pick_str(head, "ref", "label", "branch"))
        target = (_pick_str(obj, "target_branch", "base_ref")
                  or _pick_str(base, "ref", "label", "branch"))
        sha = (_pick_str(head, "sha")
               or _pick_str(obj, "sha", "head_sha")
               or _pick_str(diff_refs, "head_sha"))
        base_sha = (_pick_str(base, "sha") or _pick_str(obj, "base_sha")
                    or _pick_str(diff_refs, "base_sha"))
        web = _pick_str(obj, "web_url", "html_url")
    else:
        source = (_pick_str(head, "ref", "label", "branch")
                  or _pick_str(obj, "source_branch", "head_ref", "head_branch"))
        target = (_pick_str(base, "ref", "label", "branch")
                  or _pick_str(obj, "target_branch", "base_ref"))
        sha = _pick_str(head, "sha") or _pick_str(obj, "head_sha", "sha")
        base_sha = _pick_str(base, "sha") or _pick_str(obj, "base_sha")
        web = _pick_str(obj, "html_url", "web_url")
    return {"source_branch": source or None,
            "target_branch": target or None,
            "sha": sha or None,
            "base_sha": base_sha or None,
            "web_url": web or None}


class WebhookDialect:

    def normalize(self, payload: dict, event_header: str, source: str,
                  event_map_overrides: dict | None = None) -> dict:
        raise NotImplementedError

    def verify(self, headers: dict, raw_body: bytes, secret: str,
               card=None) -> "tuple[bool, str]":
        """验签。

        ``card`` 可选：验签头名与算法前缀是平台差异（GitHub ``X-Hub-Signature-256`` +
        ``sha256=`` 前缀、Gitea ``X-Gitea-Signature`` + 裸 hex），由平台卡声明；
        传 None 时沿用 GitHub 约定（历史调用点行为不变）。
        """
        raise NotImplementedError


# GitHub 族验签的缺省形态；平台卡可逐键覆盖（Gitea 换头名 + 去前缀）。
_GH_SIG_HEADER = "x-hub-signature-256"
_GH_SIG_PREFIX = "sha256="


def _sig_spec(card) -> "tuple[str, str]":
    """(验签头名小写, 值前缀)。

    缺省规则分两档，都是"跟着头名走"：
    - 头名未声明（=还是 GitHub 的 X-Hub-Signature-256）→ 前缀按 GitHub 的 ``sha256=``；
      想把前缀去掉就把头名写上（哪怕写的就是 X-Hub-Signature-256）。
    - 头名声明了但前缀没声明 → 裸 hex。因为"换头名"本身就是换平台，GitHub 之外发
      HMAC 的平台（Gitea、Bitbucket Server）都是裸 hex，让作者少写一个空串更不容易踩坑。
    """
    if card is None:
        return _GH_SIG_HEADER, _GH_SIG_PREFIX
    header = str(getattr(card, "webhook_sig_header", "") or "").strip().lower()
    prefix = getattr(card, "webhook_sig_prefix", None)
    if not header:
        return _GH_SIG_HEADER, (_GH_SIG_PREFIX if prefix in (None, "") else str(prefix))
    return header, ("" if prefix is None else str(prefix))


def verify_basic_auth(headers: dict, secret: str) -> "tuple[bool, str]":
    """``Authorization: Basic base64(<用户名>:<口令>)`` 形态的 webhook 口令校验。

    Azure DevOps Service Hooks 的「webhook 口令」就是这种形态：用户名位由平台填写、
    内容不固定（ADO 界面只让填"密码"），因此只比对第一个冒号之后的部分。
    口令为空时一律拒绝——不能把"没配口令"当成"任何口令都对"。
    """
    _h = {str(k).lower(): v for k, v in (headers or {}).items()}
    raw = str(_h.get("authorization") or "").strip()
    if not raw:
        return False, "missing signature"
    scheme, _, payload = raw.partition(" ")
    if scheme.lower() != "basic" or not payload.strip():
        return False, "missing signature"
    try:
        decoded = _b64.b64decode(payload.strip(), validate=True).decode("utf-8", "replace")
    except Exception:
        return False, "signature mismatch"
    _user, sep, password = decoded.partition(":")
    if not sep or not secret:
        return False, "signature mismatch"
    if _hmac.compare_digest(password, secret):
        return True, ""
    return False, "signature mismatch"


class GitHubDialect(WebhookDialect):

    _EVENT_MAP = {
        "push": PUSH,
        "ping": "ping",
        "issues": ISSUE_OPENED,
        "issue": ISSUE_OPENED,
        "issue_comment": ISSUE_COMMENT,
        "pull_request": PR_OPENED,
        "pull_request_review": PR_REVIEW,
        "note": ISSUE_COMMENT,
        "merge_request": PR_OPENED,
        "tag_push": "tag_push",
        "release": "release",
    }

    @staticmethod
    def _canonical_event_header(event_header: str) -> str:
        h = str(event_header or "").strip().lower()
        if h.endswith(" hook"):
            h = h[:-len(" hook")].strip()
        return h.replace(" ", "_")

    def _issue_type(self, action: str, payload: dict) -> str:
        changes = payload.get("changes") or {}
        if action in ("opened", "open", "created"):
            return ISSUE_OPENED
        if action in ("closed", "close"):
            return ISSUE_CLOSED
        if action in ("reopened", "reopen"):
            return ISSUE_REOPENED
        if action in ("updated", "update", "edit", "edited"):
            if "assignees" in changes or "assignee" in changes:
                return ISSUE_ASSIGNED
            if "labels" in changes:
                return ISSUE_LABELED
            return ISSUE_UPDATED
        if action in ("assigned", "assign", "unassigned", "unassign"):
            return ISSUE_ASSIGNED
        if action in ("labeled", "label", "unlabeled", "unlabel"):
            return ISSUE_LABELED
        return ISSUE_UPDATED

    def _pr_type(self, action: str, payload: dict) -> str:
        obj = payload.get("pull_request") or payload.get("pr") or {}
        merged = obj.get("merged") if isinstance(obj, dict) else None
        if action in ("merge", "merged"):
            return PR_MERGED
        if action in ("closed", "close"):
            return PR_MERGED if merged else PR_CLOSED
        if action in ("opened", "open"):
            return PR_OPENED
        if action in ("synchronize", "updated", "edited"):
            return PR_UPDATED
        return PR_UPDATED

    def normalize(self, payload: dict, event_header: str, source: str,
                  event_map_overrides: dict | None = None) -> dict:
        evt_map = dict(self._EVENT_MAP)
        if event_map_overrides:
            evt_map.update(event_map_overrides)
        _canon = self._canonical_event_header(event_header)
        evt = evt_map.get(_canon, event_header)
        action = str(_first(payload, "action", default=""))

        if evt in (ISSUE_OPENED,) or _canon in ("issues", "issue"):
            evt = self._issue_type(action, payload)
        elif evt in (PR_OPENED,) or _canon in ("pull_request", "merge_request"):
            evt = self._pr_type(action, payload)
        elif evt == ISSUE_COMMENT:
            _issue_obj = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
            if (_first(payload, "pull_request_url", "pull_request")
                    or (_issue_obj and _issue_obj.get("pull_request"))):
                evt = PR_COMMENT

        repo = payload.get("repository") or {}
        repo_name = repo.get("full_name") or "/".join(
            x for x in (repo.get("owner", {}).get("login") if isinstance(repo.get("owner"), dict) else "",
                        repo.get("name")) if x) or str(_first(payload, "repo", default=""))
        sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        actor = str(sender.get("login", ""))
        branch = str(_first(payload, "ref", default="")).replace("refs/heads/", "") or \
            str(((payload.get("pull_request") or {}).get("base") or {}).get("ref", ""))
        title = str((payload.get("issue") or payload.get("pull_request") or payload.get("pr") or {}).get("title", ""))
        return {"source": source, "type": evt, "repository": repo_name,
                "branch": branch, "actor": actor, "payload": payload, "title": title}

    def verify(self, headers: dict, raw_body: bytes, secret: str,
               card=None) -> "tuple[bool, str]":
        _h = {str(k).lower(): v for k, v in (headers or {}).items()}
        tok = _h.get("x-gitee-token") or ""
        if tok:
            if _hmac.compare_digest(tok, secret or "\x00"):
                return True, ""
            return False, "signature mismatch"
        sig = _h.get("x-gitee-signature") or ""
        if sig:
            if _hmac.compare_digest(sig, secret or "\x00"):
                return True, ""
            return False, "signature mismatch"
        # 头名与前缀来自平台卡：Gitea 发 X-Gitea-Signature 且是裸 hex（没有 "sha256=" 前缀），
        # 写死 X-Hub-Signature-256 会让 Gitea 的每次投递都 "missing signature"。
        sig_header, sig_prefix = _sig_spec(card)
        hub = _h.get(sig_header) or ""
        if hub:
            expected = sig_prefix + _hmac.new(
                (secret or "").encode(), raw_body, hashlib.sha256).hexdigest()
            if _hmac.compare_digest(hub, expected):
                return True, ""
            return False, "signature mismatch"
        return False, "missing signature"


class GitLabDialect(WebhookDialect):

    def _map(self, object_kind: str, action: str, payload: dict) -> str:
        changes = payload.get("changes") or {}
        if object_kind == "push":
            return PUSH
        if object_kind == "tag_push":
            return TAG_CREATED
        if object_kind == "issue":
            if action == "open":
                return ISSUE_OPENED
            if action == "close":
                return ISSUE_CLOSED
            if action == "reopen":
                return ISSUE_REOPENED
            if action == "update":
                if "assignees" in changes or "assignee_id" in changes:
                    return ISSUE_ASSIGNED
                if "labels" in changes:
                    return ISSUE_LABELED
                return ISSUE_UPDATED
            return ISSUE_UPDATED
        if object_kind == "note":
            obj = payload.get("object_attributes") or {}
            return PR_COMMENT if str(obj.get("noteable_type", "")) == "MergeRequest" else ISSUE_COMMENT
        if object_kind == "merge_request":
            if action == "merge" or (not action and
                                     (payload.get("object_attributes") or {}).get("state") == "merged"):
                return PR_MERGED
            if action == "close":
                return PR_CLOSED
            if action == "reopen":
                return PR_OPENED
            if action == "open":
                return PR_OPENED
            return PR_UPDATED
        return object_kind

    def normalize(self, payload: dict, event_header: str, source: str,
                  event_map_overrides: dict | None = None) -> dict:
        kind = str(payload.get("object_kind", ""))
        obj = payload.get("object_attributes") or {}
        action = str(obj.get("action", "")).lower()
        evt = ""
        if event_map_overrides and kind in event_map_overrides:
            evt = str(event_map_overrides[kind])
        if not evt:
            evt = self._map(kind, action, payload)
        repo = ((payload.get("project") or {}).get("path_with_namespace")
                or (payload.get("repository") or {}).get("url", ""))
        actor = str((payload.get("user") or {}).get("username", ""))
        branch = str(obj.get("source_branch", "")) or str(_first(payload, "ref", default="")).replace("refs/heads/", "")
        return {"source": source, "type": evt, "repository": repo,
                "branch": branch, "actor": actor, "payload": payload,
                "title": str(obj.get("title", ""))}

    def verify(self, headers: dict, raw_body: bytes, secret: str,
               card=None) -> "tuple[bool, str]":
        # GitLab 的 webhook 只发明文口令头 X-Gitlab-Token，没有可配置的验签头；
        # card 参数只为与基类签名对齐（调用方统一传卡）。
        _h = {str(k).lower(): v for k, v in (headers or {}).items()}
        token = _h.get("x-gitlab-token") or ""
        if not token:
            return False, "missing signature"
        if _hmac.compare_digest(token, secret or "\x00"):
            return True, ""
        return False, "signature mismatch"


class AzureDevOpsDialect(WebhookDialect):
    """Azure DevOps Service Hooks 载荷。

    ADO 的投递信封与 GitHub/GitLab 完全不同：没有事件头，事件名在 ``eventType``
    里（``git.push`` / ``git.pullrequest.created`` ...），业务对象挂在 ``resource``
    下，仓库是 ``resource.repository`` / ``resource.pullRequest.repository``。
    也没有任何签名机制（Service Hooks 只支持 Basic 口令），所以验签在
    ``GenericBackend`` 里按卡上的 ``webhook_verify=basic_auth`` 分派。
    """

    def _map(self, event_type: str, resource: dict) -> str:
        et = str(event_type or "").strip().lower()
        if et in ("git.push", "git.pushed"):
            _refs = [str((r or {}).get("name") or "")
                     for r in (resource.get("refUpdates") or []) if isinstance(r, dict)]
            return TAG_CREATED if _refs and all(
                r.startswith("refs/tags/") for r in _refs if r) else PUSH
        if et == "git.pullrequest.created":
            return PR_OPENED
        if et == "git.pullrequest.merged":
            return PR_MERGED
        if et == "git.pullrequest.updated":
            _pr = resource.get("pullRequest") if isinstance(resource.get("pullRequest"), dict) else {}
            _st = str(_pr.get("status") or "").lower()
            if _st == "completed":
                return PR_MERGED
            if _st == "abandoned":
                return PR_CLOSED
            return PR_UPDATED
        if et.endswith("pullrequestcomment.created"):
            return PR_COMMENT
        if et.endswith("pullrequestcomment.updated"):
            return PR_COMMENT
        if et.startswith("workitem."):
            _kind = et.split(".", 1)[1]
            if _kind == "created":
                return ISSUE_OPENED
            if _kind == "deleted":
                return ISSUE_CLOSED
            return ISSUE_UPDATED
        return et

    def normalize(self, payload: dict, event_header: str, source: str,
                  event_map_overrides: dict | None = None) -> dict:
        event_type = str(_first(payload, "eventType", default=""))
        resource = payload.get("resource") if isinstance(payload.get("resource"), dict) else {}
        evt = ""
        if event_map_overrides and event_type in event_map_overrides:
            evt = str(event_map_overrides[event_type])
        if not evt:
            evt = self._map(event_type, resource)

        repo_obj = resource.get("repository") if isinstance(resource.get("repository"), dict) else {}
        _pr = resource.get("pullRequest") if isinstance(resource.get("pullRequest"), dict) else {}
        if not repo_obj and isinstance(_pr.get("repository"), dict):
            repo_obj = _pr["repository"]
        _proj = repo_obj.get("project") if isinstance(repo_obj.get("project"), dict) else {}
        _project = str(_proj.get("name") or "")
        _repo_name = str(repo_obj.get("name") or "")
        repo_name = f"{_project}/{_repo_name}" if _project and _repo_name else _repo_name

        actor = ""
        for key in ("pushedBy", "createdBy", "closedBy", "revisedBy", "commentedBy"):
            _who = resource.get(key) if isinstance(resource.get(key), dict) else {}
            actor = str(_who.get("uniqueName") or _who.get("displayName") or "")
            if actor:
                break
        if not actor:
            _comment = resource.get("comment") if isinstance(resource.get("comment"), dict) else {}
            _author = _comment.get("author") if isinstance(_comment.get("author"), dict) else {}
            actor = str(_author.get("uniqueName") or _author.get("displayName") or "")

        # PR 的来源分支在 resource.pullRequest 里，push 的在 resource.refUpdates 里
        branch = str(_pr.get("sourceRefName") or _first(resource, "sourceRefName", default=""))
        if not branch:
            _refs = resource.get("refUpdates") or []
            if _refs and isinstance(_refs[0], dict):
                branch = str(_refs[0].get("name") or "")
        branch = branch.replace("refs/heads/", "")

        title = str(_pr.get("title") or "")
        return {"source": source, "type": evt, "repository": repo_name,
                "branch": branch, "actor": actor, "payload": payload, "title": title}

    def verify(self, headers: dict, raw_body: bytes, secret: str,
               card=None) -> "tuple[bool, str]":
        # ADO 不签名。卡上若把 webhook_verify 配成 basic_auth，GenericBackend 已经先按
        # Authorization 头比对口令并直接返回；走到这里说明配了本方言不支持的验签方式 → fail-closed。
        return False, "unsupported signature scheme"


_DIALECTS = {"github": GitHubDialect, "gitlab": GitLabDialect,
             "azuredevops": AzureDevOpsDialect}


def get_dialect(name: str) -> "WebhookDialect | None":
    cls = _DIALECTS.get(name)
    return cls() if cls else None


class GenericBackend(VcsBackend):

    def __init__(self, card, dialect: WebhookDialect):
        self.card = card
        self.dialect = dialect
        self.name = card.provider
        self.webhook_path = card.webhook_path
        self.event_header_key = card.event_header

    def normalize(self, raw, event_header) -> dict:
        payload = self.decode_payload(raw)
        evt = self.dialect.normalize(payload, event_header, self.card.provider,
                                      self.card.event_map_overrides)
        from .canonical import build_canonical
        return build_canonical(self.card.provider, evt,
                               str(payload.get("action") or ""), card=self.card)

    def verify(self, headers: dict, raw_body: bytes, secret: str) -> "tuple[bool, str]":
        # webhook_verify 是卡上独立的能力位，与"载荷长什么样"（dialect）正交：
        # 同一方言下有的平台发 HMAC（GitHub/Gitea），有的只发 Basic 口令头（ADO Service Hooks）。
        if str(getattr(self.card, "webhook_verify", "") or "") == "basic_auth":
            return verify_basic_auth(headers, secret)
        return self.dialect.verify(headers, raw_body, secret, card=self.card)
