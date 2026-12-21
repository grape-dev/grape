# Reserved Namespaces

This version implements the `issue/` namespace through the `issue` `ContextKind`. The structure of `grape-context/` leaves room for further namespaces implemented as additional `ContextKind` implementations with the same engine contracts: identity and namespace, snapshot and hash, extraction request/schema, rendering, and optional aggregation.

- `repo/` — repository-level context: architecture, modules and their responsibilities, entry points, how to run and test the project, key paths. The name is `repo/`, not `code/`: the namespace carries repository-level orientation, while file- or symbol-level summaries are a separate, finer-grained concern outside this design.
- `doc/` — document-level context: one unit per managed document with its own snapshot, extraction schema, and rendered files.
- `pr/` — reserved for pull-request-level context if that kind is designed; a pull request unit would use the same engine contracts and its own namespace layout.

Each namespace is registered in `KindRegistry` and defines its own unit key rules, snapshot and extraction schema, front-matter, directory layout, renderer, and optional aggregate hooks. The engine, queue, publisher, manifest envelope, and governance loops remain unchanged.
