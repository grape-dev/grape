## Comments

A comment carries what the code cannot say for itself — the reasoning the statements do not show. Never restate what the code already expresses. Write the fewest words that carry it; a reader should take the comment for the design and never learn what was tried and abandoned.

- **No history.** Never write "this used to be X until we hit Y, so it is now Z". State Z. A reader made to follow a change carries a design that no longer exists.
- **What it assumes.** Say what the code relies on and what fails without it.
- **Self-contained.** Keep the reasoning where the code is — not in a design doc, a section number or another file. A pointer stops being true the moment its target moves or is deleted. Cite a source only for a measured fact, beside the measurement.
- **No quantities.** Avoid "three steps", "two maps", "five tools". A count goes stale the first time one is added or removed; name the thing, or describe its shape.
- **No deictic or positional references.** Avoid "the above", "the first", "this one", "line 42", "the next step". Describe the thing itself, so the sentence survives a reformat.

## Code

Find the root cause before you change anything — what the problem really is, not what it looks like — then fix that cause with the standard solution. Removing the symptom while the real path stays wrong is not a fix.

- **Standard, not a workaround.** Use the mechanism the language, the framework or the existing design offers for this case. If the standard way does not fit, say why and change the design rather than patching around it.
- **Double-check before you finish.** Read the change once against what it replaces and once against what it calls: the same behaviour, the callers' expectations, the error paths. A change that was not re-read is not finished.
- **Do not over-guard.** The end-to-end path already carries its own guards. Add a check where this code owns a failure the path cannot absorb, not where another layer already answers for it.

## Unit tests

A test exists to catch a defect. Do not add one to accompany a change, and do not add one for the coverage it reports.

- **Few.** Most behaviour needs no test of its own; the feature test covers it.
- **End-to-end over unit.** Prove the feature through the path a user or a caller actually takes. Where that path reaches the logic, cover it there instead of adding a unit test.
- **A test that cannot fail protects nothing.** If no defect would turn it red, it costs maintenance and returns nothing.

## Front-end surfaces

A surface is for the user. Nothing explanatory is drawn on it, and nothing that exists to serve the developer.

- **No explanatory copy.** A surface explains neither the system, nor how a feature works, nor why something is the way it is, nor what the developer was thinking. A note that only makes sense to whoever wrote the code does not belong there.
- **Start from the user's decision.** Start from what the user is deciding on the surface you are building, then show only what that needs. Every line costs a glance; a line with no bearing on the decision spends one for nothing.
- **Names, not internals.** Show the name the product or the user gave the thing, never a type id, package name, schema key, field path or function name.
- **The product's own words.** Reuse the term a surface already uses, and keep one name per thing across surfaces.
