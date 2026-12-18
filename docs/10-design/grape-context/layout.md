# Layout

## Directory Structure

Logical context files are organized in namespaces of `ContextKind` implementations. The current `issue` kind produces:

```text
grape-context/
  manifest.json
  issue/
    index.md
    similar.md
    <source>-issue-<number>/
      issue.md
      abstract.md
      overview.md
```

The current `GitStoreAdapter` maps the logical context root under `grape-context/` in the target repository. The repository's identity comes from the target binding; logical paths do not carry the owner or repository name.

## Issue Directory Naming

An issue directory is named `<source>-issue-<number>`. `<source>` is the short name of the source platform (`github`, `gitcode`, `gitee`, and so on; a second instance of the same platform uses a distinct short name configured for the target). `<number>` is the issue number on that platform. The directory name contains only the source and the number; state and type live in the front-matter, so the path stays stable when the issue changes state.

## Files of an Issue

Each issue directory holds three Markdown files describing the same issue at increasing depth:

- `issue.md` — the issue itself, the most detailed file: front-matter, title and metadata, body, comments in chronological order, and the generated description of each image.
- `abstract.md` — the short guide to the issue.
- `overview.md` — the detailed guide to the issue.

The three files are one issue in three levels of detail, not three different kinds of content. The agent reads `abstract.md` first and continues to `overview.md` or `issue.md` only if needed. The guide files follow the language of the source issue and state no conclusion the source does not state; a guide is a reading of the source text. `abstract.md` stays within roughly 300 characters and `overview.md` within roughly 2000 characters; `overview.md` is free prose and does not impose fixed sections.

## Front-Matter

Every file starts with YAML front-matter carrying the source identity and state:

```yaml
---
source: github:<owner>/<repo>#123
state: open
---
```

`state` is the platform's own value (`open`, `closed`, or whatever the platform reports). `issue.md` additionally carries the issue's linked platform objects as front-matter keys:

```yaml
---
source: github:<owner>/<repo>#123
state: closed
linked_prs:
  - number: 456
    url: <url>
  - number: 789
    url: <url>
closed_by: 456
linked_commits:
  - sha: <sha>
    url: <url>
---
```

`linked_prs` and `linked_commits` are lists because one issue can be linked to multiple pull requests and commits. `closed_by` appears when the platform names the object that closed the issue. Missing links are written as empty lists or omitted, never as placeholders.

## `issue.md`

The content order is fixed:

1. front-matter;
2. title and metadata: author, created and updated times, labels, and the original URL;
3. the issue body, verbatim;
4. comments in chronological order;
5. images in place, each followed by its generated description.

A comment is rendered with a header line:

```text
### comment-3 · <author> · <time> · <url>
reply_to: comment-1
```

`comment-N` is the comment's position in chronological order, starting at 1, local to the issue; the platform comment id and link are in the URL. `reply_to` is present when this comment replies to another comment; the platform's thread or reply metadata supplies it when the platform has one.

## Comment Quote References

A reply often quotes the text of an earlier comment. The quoted text is not repeated in `issue.md`; it appears once, in the comment it comes from, and the quoting comment carries a pointer:

```text
↳ quote comment-1 lines 12–20
```

- Line numbers refer to the target comment's body as rendered in `issue.md`, counting from 1; the comment header and front-matter are not counted.
- A quote that covers several ranges of the target comment produces several ranges: `lines 3–5, 12–20`.
- A quote that matches only part of a line is still written with the line range and marked `partial`: `quote comment-1 lines 12–20 partial`.
- A comment can quote several comments; each quote block becomes its own pointer, and `reply_to` appears once in the comment header.
- A nested quote resolves to the original comment where the quoted text first appears, not to the intermediate reply that quoted it again.
- A quote block that matches no comment or line in the issue keeps its original text and is marked `↳ quote (source not found)`.
- When the platform declares a reply relationship, that relationship supplies `reply_to`; quote blocks are still matched to their target comments, so both can appear in one comment.
- When the quoted comment was later deleted or is otherwise absent from the issue, the quote keeps its text and is marked `quote (source not found)`.

## Images

An image in the body or a comment keeps its original position, URL, and alt text verbatim. Image bytes are fetched as `Asset` values through `SourcePort.fetch_asset` and described within the same extraction pass that produces the issue's guides and topics. Immediately after the image in `issue.md`, the recognized text is written and marked as generated:

```text
![screenshot](<url>)

图片内容（自动生成）：<description of the image>
```

The marker states that the text is generated, not source text; it carries no model name or generation metadata. When an image fails permanently (for example a host outside the allowed set, a non-image content type, or an explicit 404/410), the marker states the failure without inventing content: `图片内容（自动生成）：获取失败（<reason>）`. A retryable image fetch failure (timeout, 5xx, 429) fails the generation round and is retried with backoff instead of publishing a partial description. Image binaries are not stored in the repository, and there is no separate image cache table or image retry state.

Guides are generated from snapshot text only; image descriptions appear in `issue.md` and do not change `abstract.md` or `overview.md`.

## `issue/index.md`

`issue/index.md` documents the issue directory itself: what the directories and files are, the naming rule, how to find an issue, and how `similar.md` is used. It is a structure and search guide, not a list of every issue.

- One issue directory is `issue/<source>-issue-<number>/`, holding `issue.md`, `abstract.md`, `overview.md` in increasing depth.
- To open a known issue, use its source and number directly: `issue/github-issue-123/abstract.md`.
- To find an issue by topic without a number, search the guides or projections: `rg "<keyword>" issue/*/abstract.md`, widening to `issue/*/issue.md` for the source text.
- To find related history for an issue, look up the issue in `issue/similar.md` and read the other issues listed under the same heading.

## `issue/similar.md`

`issue/similar.md` groups issues by module feature above the individual issue directories. Its format and rules are defined in [similar.md](similar.md).

## Generated Directory

Everything under `grape-context/` is generated by Grape. A manual edit creates a file hash mismatch between the published `Manifest` and the actual files; `GovernanceChecker` detects it and re-enqueues the affected unit or aggregate. A change to the context is a change to the source or to the generator.

## Manifest

The logical `Manifest` is the published content authority. The current `GitStoreAdapter` serializes it to `grape-context/manifest.json` and commits it with the generated files, so a fresh deployment resumes from the published state. It carries a `schema_version` and per-kind version information; when the recorded envelope or kind version is newer than the implementation, or the manifest cannot be parsed, it is treated as invalid and fails closed rather than being interpreted under the wrong schema.

The manifest contains:

- `entries`: one `ManifestEntry` per unit, keyed by `UnitKey`, with `kind`, `source_ref`, `source_hash`, `kind_version`, and the hashes of the unit's generated files. For the issue kind the files are `issue.md`, `abstract.md`, and `overview.md`.
- `aggregates`: one `AggregateEntry` per kind aggregate, with the kind, group state (for the issue kind, the headings and members of `similar.md`), an `input_hash` over the aggregate inputs, and the hashes of aggregate files (`similar.md` and `index.md` for the issue kind).
- The source configuration fingerprint (`sources_fingerprint`) used to generate the entries.

Scheduling data is not part of the manifest: queue rows (`WorkItem` state, attempts, next retry time, generated payload, rendered files, optional aggregate delta), locks, and `AggregateSchedule` state belong to the queue/state store.
