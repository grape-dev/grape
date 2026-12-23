# grape-context

`grape-context` is Grape's context knowledge capability. A generic engine maintains analyzed context as Markdown files in a knowledge store, keeping the published state and its manifest as the content authority. The current implementation stores the context in the target Git repository under `grape-context/`, committed to the target's configured context branch (its `base_branch`, defaulting to the repository default branch), so a coding agent working in the repository reads it as ordinary files without calling a service or integrating with an API.

The engine is independent of the kind of knowledge it maintains. Knowledge kinds are pluggable through the `ContextKind` contract; `issue` is the current implementation, and the same engine can host repository, document, or other kinds in separate namespaces.

## Documents

- [position.md](position.md) — what the capability is and is not, and the principles it follows
- [architecture.md](architecture.md) — engine, ports, `ContextKind` contract, storage abstraction, and the publishing lifecycle
- [layout.md](layout.md) — directory structure, file formats, front-matter, comment references, images, and the manifest
- [sources.md](sources.md) — source bindings, issue snapshot, content hash, and source removal
- [similar.md](similar.md) — the cross-issue grouping in `issue/similar.md`
- [lifecycle.md](lifecycle.md) — triggers, change detection, generation, publishing, governance, and evolution
- [code-context.md](code-context.md) — reserved `repo/` and `doc/` namespaces
- [pending-values.md](pending-values.md) — numeric defaults, override paths, and pending measurements

Architecture diagrams: [diagrams/grape-context-c4.drawio](diagrams/grape-context-c4.drawio) (`L1` system context, `L2` containers, `L3` components, `L4` issue use-case flow).
