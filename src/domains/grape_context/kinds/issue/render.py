from __future__ import annotations

from urllib.parse import urljoin

from src.domains.grape_context.core.markdown import front_matter
from src.domains.grape_context.core.match import match_quote
from src.domains.grape_context.core.paths import namespace_path
from src.domains.grape_context.domain.models import FileSet, Generated, Snapshot
from src.domains.grape_context.kinds.issue import identity, images


def _description_map(snapshot: Snapshot, generated: Generated) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in generated.payload.get("images") or []:
        url = str(item.get("url") or "")
        key = images.canonical_image_key(url)
        if not key:
            continue
        if item.get("description"):
            out[key] = f"图片内容（自动生成）：{item['description']}"
        elif item.get("error"):
            out[key] = f"图片内容（自动生成）：获取失败（{item['error']}）"
    return out


def _insert_descriptions(text: str, base_url: str, snapshot: Snapshot,
                         desc: dict[str, str]) -> str:
    if not text or not desc:
        return text
    lines = text.splitlines()
    out: list[str] = []
    for line in lines:
        out.append(line)
        for raw_url in images.line_image_urls(line):
            url = urljoin(base_url or "", raw_url.strip())
            key = images.canonical_image_key(url)
            if key in desc:
                out.append("")
                out.append(desc[key])
    return "\n".join(out)


def _format_ranges(ranges: list[tuple[int, int]]) -> str:
    return ", ".join(f"{a}" if a == b else f"{a}–{b}" for a, b in ranges)


def _render_comment_body(body: str, previous: list[tuple[int, str]]) -> str:
    lines = body.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith(">"):
            block: list[str] = []
            while i < len(lines) and lines[i].lstrip().startswith(">"):
                raw = lines[i].lstrip()[1:]
                if raw.startswith(" "):
                    raw = raw[1:]
                block.append(raw)
                i += 1
            quote_text = "\n".join(block)
            match = None
            target_idx = 0
            for idx, prev_body in reversed(previous):
                m = match_quote(quote_text, prev_body)
                if m["matched"]:
                    match = m
                    target_idx = idx
                    break
            if match:
                suffix = " partial" if match["partial"] else ""
                out.append(f"↳ quote comment-{target_idx} lines {_format_ranges(match['ranges'])}{suffix}")
            else:
                out.extend("> " + line for line in block)
                out.append("↳ quote (source not found)")
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def render_issue_md(snapshot: Snapshot, generated: Generated | list[dict] | None = None) -> str:
    if not isinstance(generated, Generated):
        generated = Generated(kind="issue", payload={"images": list(generated or [])})
    p = snapshot.payload
    ref = snapshot.source_ref
    desc = _description_map(snapshot, generated)
    issue_url = str(p.get("url") or "")
    fields = {
        "source": ref.source_identity,
        "state": p.get("state", ""),
        "linked_prs": p.get("linked_prs") or [],
        "closed_by": p.get("closed_by", ""),
        "linked_commits": p.get("linked_commits") or [],
    }
    out = [front_matter(fields).rstrip("\n"), ""]
    out.append(f"# {p.get('title', '')}".rstrip())
    out.append("")
    meta = [
        f"- author: {p.get('author', '')}",
        f"- created: {p.get('created_at', '')}",
        f"- updated: {p.get('updated_at', '')}",
        f"- state: {p.get('state', '')}",
        f"- url: {issue_url}",
    ]
    labels = p.get("labels") or []
    if labels:
        meta.append(f"- labels: {', '.join(str(x) for x in labels)}")
    out.extend(meta)
    body = _insert_descriptions(str(p.get("body") or ""), issue_url, snapshot, desc)
    if body:
        out.extend(["", body])
    comments = list(p.get("comments") or [])
    id_to_index = {
        str(comment.get("id")): idx
        for idx, comment in enumerate(comments, start=1)
        if comment.get("id") not in (None, "")
    }
    previous: list[tuple[int, str]] = []
    for idx, comment in enumerate(comments, start=1):
        header = (f"### comment-{idx} · {comment.get('author', '')} · "
                  f"{comment.get('created_at', '')} · {comment.get('url', '')}")
        out.extend(["", header])
        reply_to = comment.get("reply_to")
        if reply_to not in (None, ""):
            target_idx = id_to_index.get(str(reply_to))
            if target_idx is not None and target_idx != idx:
                out.append(f"reply_to: comment-{target_idx}")
        rendered_body = _render_comment_body(str(comment.get("body") or ""), previous)
        rendered_body = _insert_descriptions(rendered_body, issue_url, snapshot, desc)
        if rendered_body:
            out.extend(["", rendered_body])
        previous.append((idx, str(comment.get("body") or "")))
    return "\n".join(out).rstrip() + "\n"


def render_guides(snapshot: Snapshot, generated: Generated) -> dict[str, str]:
    p = snapshot.payload
    fields = {"source": snapshot.source_ref.source_identity, "state": p.get("state", "")}
    fm = front_matter(fields)
    return {
        "abstract.md": fm + "\n" + str(generated.payload.get("abstract") or "").strip() + "\n",
        "overview.md": fm + "\n" + str(generated.payload.get("overview") or "").strip() + "\n",
    }


def render_files(snapshot: Snapshot, generated: Generated) -> FileSet:
    unit_key = identity.unit_key(snapshot.source_ref)
    base = namespace_path("issue", unit_key)
    files = {
        f"{base}/issue.md": render_issue_md(snapshot, generated),
    }
    for name, content in render_guides(snapshot, generated).items():
        files[f"{base}/{name}"] = content
    return FileSet(files)
