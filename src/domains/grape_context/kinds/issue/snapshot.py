from __future__ import annotations

from typing import Any

from src.domains.grape_context.core.canonical import content_hash, utc_fixed_sec
from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.domain.models import Snapshot, SourceBinding, SourceRef, UnitTrigger
from src.domains.grape_context.kinds.issue import identity
from src.domains.grape_context.kinds.issue.images import canonical_image_key, extract_images


def issue_url(raw_issue: dict[str, Any], ref: SourceRef) -> str:
    for key in ("html_url", "web_url", "url", "issue_url"):
        value = raw_issue.get(key)
        if value:
            return str(value)
    return ""


def _author(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("login") or raw.get("username") or raw.get("name") or "")
    return str(raw or "")


def decode_snapshot(ref: SourceRef, raw: dict[str, Any]) -> Snapshot:
    if not isinstance(raw, dict):
        raise ValidationError("issue snapshot payload must be an object")
    issue = raw.get("issue") if isinstance(raw.get("issue"), dict) else raw
    number = str(issue.get("number") or issue.get("iid") or ref.object_id)
    title = str(issue.get("title") or "")
    body = str(issue.get("body") or issue.get("description") or "")
    state = str(issue.get("state") or "")
    url = issue_url(issue, ref)
    labels_raw = issue.get("labels") or []
    labels: list[str] = []
    for label in labels_raw:
        if isinstance(label, dict):
            name = label.get("name")
        else:
            name = label
        if name:
            labels.append(str(name))
    labels = sorted(set(labels))

    comments_raw = raw.get("comments") if isinstance(raw.get("comments"), list) else []
    comments: list[dict[str, Any]] = []
    for c in comments_raw:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or c.get("note_id") or c.get("comment_id") or "")
        reply_to = c.get("reply_to")
        if isinstance(reply_to, dict):
            reply_to = reply_to.get("id") or reply_to.get("comment_id")
        comments.append({
            "id": cid,
            "author": _author(c.get("author") or c.get("user")),
            "created_at": utc_fixed_sec(c.get("created_at") or c.get("created") or c.get("updated_at")),
            "body": str(c.get("body") or c.get("text") or c.get("note") or ""),
            "reply_to": str(reply_to) if reply_to not in (None, "") else "",
            "url": str(c.get("url") or c.get("web_url") or ""),
        })
    comments.sort(key=lambda c: (c["created_at"], c["id"]))

    linked_prs_raw = raw.get("linked_prs") or issue.get("linked_prs") or []
    linked_prs: list[dict[str, Any]] = []
    for pr in linked_prs_raw:
        if not isinstance(pr, dict):
            continue
        num = pr.get("number") or pr.get("iid")
        if num is None:
            continue
        linked_prs.append({"number": int(num), "url": str(pr.get("url") or pr.get("html_url") or "")})
    linked_prs.sort(key=lambda p: p["number"])

    linked_commits_raw = raw.get("linked_commits") or issue.get("linked_commits") or []
    linked_commits: list[dict[str, Any]] = []
    for commit in linked_commits_raw:
        if not isinstance(commit, dict):
            continue
        sha = str(commit.get("sha") or commit.get("id") or "")
        if not sha:
            continue
        linked_commits.append({"sha": sha, "url": str(commit.get("url") or commit.get("html_url") or "")})
    linked_commits.sort(key=lambda c: c["sha"])

    closed_by = raw.get("closed_by") or issue.get("closed_by") or ""
    if isinstance(closed_by, dict):
        closed_by = closed_by.get("number") or closed_by.get("id") or ""

    assets = extract_images(body, url, ref)
    for c in comments:
        for asset in extract_images(c["body"], url, ref):
            if asset.canonical_key not in {a.canonical_key for a in assets}:
                assets.append(asset)

    payload = {
        "number": number,
        "title": title,
        "body": body,
        "author": _author(issue.get("author") or issue.get("user")),
        "created_at": utc_fixed_sec(issue.get("created_at") or issue.get("created")),
        "updated_at": utc_fixed_sec(issue.get("updated_at") or issue.get("updated")),
        "state": state,
        "labels": labels,
        "url": url,
        "comments": comments,
        "linked_prs": linked_prs,
        "linked_commits": linked_commits,
        "closed_by": str(closed_by) if closed_by not in (None, "") else "",
    }
    return Snapshot(kind="issue", source_ref=ref, payload=payload, assets=assets)


def hash_snapshot(snapshot: Snapshot) -> str:
    ref = snapshot.source_ref
    p = snapshot.payload
    projection = {
        "source": {
            "short_name": ref.short_name,
            "provider": ref.provider,
            "owner": ref.owner,
            "repo": ref.repo,
            "number": str(ref.object_id),
        },
        "number": p.get("number", ""),
        "title": p.get("title", ""),
        "body": p.get("body", ""),
        "author": p.get("author", ""),
        "created_at": p.get("created_at", ""),
        "updated_at": p.get("updated_at", ""),
        "state": p.get("state", ""),
        "labels": list(p.get("labels") or []),
        "comments": list(p.get("comments") or []),
        "linked_prs": list(p.get("linked_prs") or []),
        "linked_commits": list(p.get("linked_commits") or []),
        "closed_by": p.get("closed_by", ""),
        "url": p.get("url", ""),
        "images": [a.canonical_key for a in snapshot.assets],
    }
    return content_hash(projection)


def normalize_event(payload: dict[str, Any], target_key: str,
                    binding: SourceBinding) -> list[UnitTrigger]:
    if not isinstance(payload, dict):
        return []
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else None
    if issue is None and isinstance(payload.get("object_attributes"), dict):
        issue = payload["object_attributes"]
    if issue is None and payload.get("number") is not None:
        issue = payload
    if not isinstance(issue, dict):
        return []
    action = str(payload.get("action") or payload.get("object_action") or issue.get("action") or "").lower()
    if action in ("deleted", "destroyed"):
        return []
    number = issue.get("number") or issue.get("iid")
    if number in (None, "") or not str(number).isdigit() or int(str(number)) <= 0:
        return []
    ref = SourceRef(
        kind="issue",
        target_key=target_key,
        short_name=binding.short_name,
        provider=binding.provider,
        owner=binding.owner,
        repo=binding.repo,
        object_id=str(number),
    )
    return [UnitTrigger(kind="issue", target_key=target_key, source_ref=ref,
                        origin="webhook", force=False)]
