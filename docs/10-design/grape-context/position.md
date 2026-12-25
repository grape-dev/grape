# Position

`grape-context` is Grape's context knowledge capability. It maintains analyzed context in a knowledge store so that every coding agent working on a target has it available as ordinary files. The current knowledge store implementation is the target Git repository: context lives under `grape-context/` on the target's configured context branch (its `base_branch`; when unset, the repository default branch), versioned with the code.

## What It Is

Issues are the entry point of most coding tasks in Grape. Today the issue text reaches a coding agent only through the task prompt and platform-side knowledge stores, and the history of related issues is not pre-analyzed anywhere. When an agent receives "resolve issue #123", it must inspect other issues one by one to find the related history. `grape-context` removes that work: for every issue unit, the store contains the issue itself and two reading guides of different depth, and for the whole issue set it contains a grouping of issues by module feature, all generated and kept current by Grape.

The capability is built as a kind-independent engine with pluggable `ContextKind` implementations. `issue` is the current kind. Future kinds (for example `repo` and `doc`) plug into the same engine through the `ContextKind` contract without changing trigger handling, scheduling, generation, publishing, manifest, or governance.

## What It Is Not

- It is not a read-only copy of the issue platform: the source issue remains the authority. `issue.md` projects the issue as a snapshot; the platform link stays in the file.
- It is not an editable knowledge base: the context is generated and maintained by Grape; content changes are made by the generator, never by a person or an agent.
- It is not a retrieval service: there is no query API or index database; the published files and their layout are the interface.
- It is not an agent's memory: it contains facts and guides about issues, repositories, and other managed sources, not the history of an agent's own sessions.
- It is not tied to Git storage: the current `KnowledgeStorePort` implementation is `GitStoreAdapter` and the target Git repository, while other storage implementations can satisfy the same port.

## Principles

- **The repository is the coding agent's context in the current implementation.** The published files live in the target repository on the target's configured context branch (`base_branch`, defaulting to the default branch), versioned with the code, and are readable after a clone.
- **The engine speaks its own domain language.** Orchestration, `ContextKind` implementations, and `core` operate on domain types such as `ContextTarget`, `UnitKey`, `SourceRef`, `UnitTrigger`, `Snapshot`, `Generated`, `FileSet`, `Manifest`, `PublishedState`, and `WorkItem`. External concepts—Git branches, databases, model providers, platform payloads—stay inside adapters.
- **Three depths of the same content.** For the issue kind, `abstract.md`, `overview.md`, and `issue.md` are the issue at increasing detail; the agent chooses how deep to read.
- **The source projection is the truth.** `issue.md` is the issue itself; the guides are derived from it. Any statement in a guide can be checked against `issue.md`.
- **No generator attribution.** A generated file records its source identity and state, not which model, prompt, or generation run produced it. The content is continuously regenerated, and the model behind it can change between updates.
- **Maintenance never blocks task execution.** Updates are detected and applied in the background; a task starts immediately and reads the latest committed snapshot.
- **The published manifest is the content authority.** The engine's logical `Manifest` and `FileSet` state is authoritative. The database queue holds only scheduling state.
- **All writes go through Publisher.** Content changes are batched by `Publisher` and persisted through `KnowledgeStorePort`. In the current `GitStoreAdapter`, updates are proposed on a rolling branch derived from the base branch (`grape-context/<base>`) and merged into that base branch by pull request.
- **Triggers drive work; there is no active full enumeration.** Issue events and explicit single-unit refresh calls create scheduling work. Callers that need a full rebuild loop the single-unit refresh API. The scheduler only scans due retries, pending publishes, and due aggregates/governance.
- **Source removal is not mirrored.** If an issue is deleted or becomes invisible on the platform, its queue row is removed and the last published snapshot stays in the store unchanged.
- **ContextKind is pluggable; the engine is stable.** A new kind supplies its identity and namespace, snapshot mapping and hash, extraction request/schema, rendering, and optional aggregation. I/O stays in adapters.
