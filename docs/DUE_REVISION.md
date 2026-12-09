# DUE_REVISION — Making the index "ready to use" for a coding agent

Status: **plan only, no code written**.
Author: Chatty (analysis session).
Audience: davidel, for review and ruling.
Last updated: session end.

---

## 0. How to read this document

This is a design + implementation plan produced from an analysis
session. It records:

1. the **use case** we settled on (§1) — the thing every decision below
   is justified against;
2. the **current state** as measured in `HEAD` (§2), with exact file and
   symbol references so a reviewer can check every claim;
3. the **gaps** those two reveal (§3);
4. the **proposed changes**, split into four independent *revisions*
   A–D, ordered by cost (§4–§7);
5. a **decision log** of every point steered during the session (§8),
   so the reasoning survives the session;
6. a **risk register** (§9), **test plan** (§10), **explicit
   non-goals** (§11), and the **open questions** still awaiting a
   ruling (§12).

Nothing here has been implemented. Line numbers refer to the files as
of `HEAD = 03efef7`.

---

## 1. The use case being designed for

A developer enables the `ai-librarian-mcp` server inside their coding
agent. The libraries indexed by `ai_librarian` are meant to be
**already provisioned in the developer's environment**: Python
distributions present in site-packages, C++ include trees and built
libraries present on the system.

Under that premise the agent's job is *not* "install this for me". It
is:

1. **discover** that a capability already exists instead of
   hand-writing it (`search_library`);
2. **verify** that the existing thing actually behaves the way the task
   needs (`fetch_symbol_source` — read the real source);
3. **reference** it correctly — the right `import` / `#include`, the
   right link target, the right call form (`xxx.foo()` /
   `xxx::foo()`).

Step 3 is the new part. The stated failure mode to prevent:

> an agent that finds the right API, cannot work out how to bring it
> into scope, gives up, and hand-writes the wheel anyway — inflating
> the codebase.

So the deliverable is: **for any symbol_id, enough information to call
it**, without guessing and without a new tool the agent must learn to
select.

### 1.1 What "self-contained index" means here

Follow-on requirement from the session: the index should hold the
source itself, keyed by package-relative path, so that a symbol can be
resolved *without* the original filesystem root or GitHub clone still
existing. Reading a symbol becomes "look up REL_PATH, decompress, slice
the span" instead of "re-read a file from a root that may have moved".

This also removes the `github`-origin hole (§3.4): a remote package is
cloned once, indexed, and then its text lives in the index — subject to
a separate decision about *provisioning* the environment (§12, Q3).

### 1.2 What the agent sees, target shape

`search_library` stays exactly as it is today (identity + summary, no
source, no install block — cheap, called speculatively, 8 hits).

`fetch_symbol_source` gains three fields:

```json
{
  "symbol_id": "local:retrykit::retry",
  "qualified_name": "retry",
  "signature": "def retry(func=None, *, attempts=3, base_delay=0.5, jitter=True)",
  "...": "(all existing fields unchanged)",
  "source_text": "def retry(...):\n  ...",
  "source_location": "index",
  "package": {
    "package_id": "local:retrykit",
    "name": "retrykit",
    "version": "1.2.0",
    "language": "python",
    "interpretation": {
      "kind": "import",
      "snippet": "import retrykit",
      "symbol_ref": "retrykit.retry",
      "origin": "derived",
      "confidence": "high"
    },
    "link": {
      "cmake": "retrykit::retrykit",
      "origin": "manifest",
      "derived_from": "CMakeLists.txt"
    },
    "invocation": {
      "command": "python -m retrykit",
      "derived_from": "pyproject.toml#[project.scripts]"
    },
    "provisioning": {
      "method": "pip",
      "commands": ["pip install retrykit==1.2.0"],
      "verification": "manifest",
      "derived_from": "pyproject.toml"
    }
  }
}
```

Notes on that shape:

* `interpretation.kind` is `import` (Python), `include` (C++), or
  `unknown`.
* `provisioning` is the existing `InstallSpec`, **recast as a
  precondition** ("this should already be true") rather than an action
  ("run this"). It keeps the existing `verification` field, which is
  the safety-critical part — see §4.4.
* `origin` is one of `derived` (computed from the parsed tree),
  `manifest` (read out of a build file), `unverified` (model guess, must
  be labelled), or `unknown`.
* Multiple libraries are expressed as lists where the package is
  multi-target (`interpretation.include` may be a list; `link.cmake`
  may be a list) — §7.3.

---

## 2. Current state (measured)

Everything in this section was verified by reading the code, not
inferred.

### 2.1 The MCP surface has exactly two tools

`src/ai_librarian/mcp/server.py`

* `_SERVER_INSTRUCTIONS` (~line 55) already carries the right
  behavioural nudge: *"Before writing new utility code, search the
  indexed library with search_library; take the top result's symbol_id
  and pass it to fetch_symbol_source to read the real implementation
  (signature, docstring, source lines) before reimplementing
  anything."*
* `search_library_tool` (~line 72) → `SearchEngine.search()`
* `fetch_symbol_source_tool` (~line 86) → `SourceFetcher.fetch()`

### 2.2 `search_library` result shape

`src/ai_librarian/query/engine.py`, `_make_result_dict` (~line 93):

```python
{"symbol_id", "qualified_name", "kind", "signature", "summary",
 "package_id", "package_name"}
```

Deliberately no source text. Verified by running the real tool (§2.7).

### 2.3 `fetch_symbol_source` result shape

`src/ai_librarian/query/fetcher.py`, `SourceFetcher.fetch` (~line 101):

```python
{"symbol_id", "qualified_name", "kind", "signature", "summary",
 "package_id", "package_name",
 "coordinates": {relative_path, start_line, end_line},
 "decl_coordinates",
 "source_text", "source_url", "source_location",
 "internal_deps"  # only when include_internal_deps=True
}
```

`source_location` ∈ `{"local", "url", "unavailable"}` (§2.5).

The package record is **already loaded** at fetcher.py:107
(`self._store.get("package", record.get("package_id"))`) and then used
only for `repo_url` / `version` / `repo_subpath`. This is the natural
attachment point for package-level fields — no extra lookup needed.

### 2.4 Nothing package-level is exposed

Confirmed by running the real tools (§2.7). Present in the store,
absent from the wire:

| Field | Lives on | Why it matters to the agent |
|---|---|---|
| `install_spec` | `PackageRecord.install_spec` | how to bring the library in |
| `parameters_desc` | `SymbolMetadata` | **redundant** — see §3.2 |
| `keywords` | extracted symbol / FTS row | search-internal, not needed |
| `repo_url`, `license`, `version` | `PackageRecord` | version skew check (§3.5) |

`InstallSpec` is generated once per package at index time
(`indexer/install_spec.py:146 generate_install_spec`, called from
`cli.py:176`) and cached on the package record. Serving it is a dict
read.

`InstallSpec` fields (`models.py`, class `InstallSpec` ~line 159):

```
method       pip | cmake_fetchcontent | apt | conan | vcpkg | custom
commands     list[str]
import_snippet  str
prerequisites   list[str]
verification    "manifest" | "unverified" | "stripped"
derived_from    str | None
```

### 2.5 Source resolution is filesystem-bound, or URL, or nothing

`SourceFetcher.fetch` → `_resolve_source`:

1. `local:` package + file exists under `source_lookup_paths` →
   read span off disk (`source_location="local"`);
2. else build a viewer URL from `repo_url`/`version`/`repo_subpath` →
   `source_location="url"` (text is `None`);
3. else `source_location="unavailable"`.

Consequence: an indexed `github`-origin package yields **no text**, only
a URL. `indexer/source_loader.py` marks such loads
`temp_workspace=True` (line 579) and `cleanup_loaded_source` does
`shutil.rmtree` (line 294). The clone is deliberately destroyed.

### 2.6 The store keeps hashes, not bytes

`storage/sqlite_store.py`, storage layout comment (~lines 14–45): tables
are `meta`, `packages`, `symbols`, `symbol_dependencies`, `kv_symbol`,
`kv_package`, `kv_filestamp`, `symbols_fts`, `symbols_vec`.

`kv_filestamp` is documented as *"opaque JSON blob per source file
(content hash + mtime)"* and written in `parse_stage.py:338` as
`{**file_stamp(full), "content_hash": ...}`. No file text is stored.

**`SymbolMetadata` declares `source_snapshot` (models.py:303, assigned
line 323) and nothing in `src/` ever reads or writes it.** It is a
vestigial field — evidence the self-contained store was contemplated and
not finished.

### 2.7 Verified live behaviour (important: this was executed)

A scratch script (`.chatty/scratch/show_agent_payload.py`, gitignored)
seeded a store through the **public** `IndexStore` API with a small
Python library and called the **actual** MCP tool functions. Verbatim
results:

`search_library("retry a failing HTTP call with backoff")` returned, per
hit, exactly the 7 fields of §2.2 — e.g.:

```json
{"symbol_id": "local:retrykit::retry",
 "qualified_name": "retry", "kind": "function",
 "signature": "def retry(func=None, *, attempts=3, base_delay=0.5, jitter=True)",
 "summary": "Call func again on exception with exponential backoff ...",
 "package_id": "local:retrykit", "package_name": "retrykit"}
```

`fetch_symbol_source(...)` returned `source_location: "local"` with the
real source text, and `internal_deps: []`.

The script then printed what the store holds but the tools drop:

```
symbol.parameters_desc : {"attempts": ..., "base_delay": ..., "jitter": ...}
package.install_spec   : {"method": "pip",
                          "commands": ["pip install retrykit==1.2.0"],
                          "import_snippet": "from retrykit import retry, backoff_delays",
                          "verification": "manifest",
                          "derived_from": "pyproject.toml"}
```

Also observed: with no scripted LLM responses, rewrite / embed / rerank
each logged a warning and the search still returned results (the
documented degradation). That resilience is an asset for agent use and
should be preserved.

### 2.8 File text is already in memory during indexing

`indexer/parse_stage.py` reads and decodes every source file
(`source_bytes = handle.read()` / `.decode("utf-8", errors="replace")`,
~lines 305–307) and keeps it in `state.parse.file_texts[rel]`
(line 336). `summarize.py:677` uses it as a per-run cache.

So persisting file text needs **no re-read**: the decoded text is
already a run-scoped value at the moment of parse. Cost of Revision C is
storage, not I/O.

Caveat: `walk_source_files(self._workspace)` yields **source files
only** — manifests are discovered separately by `_scan_manifests`
(`source_loader.py:619`, list `_MANIFEST_FILES` ~line 217) and are not
in `file_texts`. Manifests must be persisted from the loader/evidence
side (§6.3).

### 2.9 Import-root machinery already exists

The language adapters already compute the mapping we need:

| Adapter | Symbol | What it computes |
|---|---|---|
| `parsing/python_adapter.py:130` | `local_module_names` | dotted module paths a `.py` file creates, incl. `__init__.py` collapse |
| `parsing/cpp_adapter.py:234` | `local_module_names` | include-root-relative chains for a file, incl. the `.../include/...` convention |
| `parsing/python_adapter.py:162` | `module_prefix` | dotted module path of a file |
| `parsing/cpp_adapter.py:203` | `import_roots` | root tokens of an include |
| `indexer/import_gate.py:156` | `ImportGate` | classifies import root as INTERNAL / KNOWN / EXTERNAL |

`qualified_name` is already fully qualified on the wire: dotted for
Python (`python_adapter.py:407` composes `parent.qualified_name + "." +
name`), `::`-scoped for C++ (`cpp_adapter.py:3`). **The "call form" of
§1.2 is therefore already delivered today**; it only needs the import /
include line in front of it.

### 2.10 CMake scanning is shallow

`indexer/source_loader.py:684 _read_cmake` extracts, by regex:

* `project(<name>)` → `project_name`
* `find_package(<name>)` and `FetchContent_Declare(<name>)` →
  `declared_dependencies`
* `add_library(...)`, `install(...)`, `EXPORT`, `ALIAS`,
  `target_link_libraries` → **not parsed**

`ManifestInfo` (namedtuple, ~line 113) carries only
`path, kind, project_name, declared_dependencies`.

---

## 3. Gaps, each with its consequence

### 3.1 G1 — `install_spec` never reaches the agent

The field exists, is validated, is cached, and is dropped before
serialization. Fix: Revision A.

### 3.2 G2 — `parameters_desc` is redundant **for the agent** (withdrawn)

An earlier draft of this plan proposed adding `parameters_desc` to the
search results so the agent understands arguments. **That proposal is
withdrawn**, on the reviewer's observation and confirmed by the live
run (§2.7): `fetch_symbol_source` already returns the definition span,
which contains the docstring and parameter names. In the demo the
docstring spells out the exact formula (`base_delay * 2 ** (n-1)`)
— strictly better than the one-line `parameters_desc` string.

`parameters_desc` keeps its job at **indexing** time: it is folded into
the FTS row (`sqlite_store.py:359`, `"; ".join(...)`), which is lexical
recall. `SymbolMetadata` is the canonical record and survives JSON
round-trips (`_NESTED_RECORDS`, models.py:289). No change proposed.

### 3.3 G3 — the Python `import_snippet` derivation is wrong for a large class of packages

`indexer/install_spec.py:335`:

```python
# The import statement is a pure function of the root folder:
# the model's guess is not needed, so it is not trusted.
import_snippet=f"import {package.root_folder_name}",
```

The *security* intent is right and is covered by a test
(`test_pip_import_snippet_is_derived_not_trusted`,
`tests/python/test_install_spec_generation.py:427`: model proposes
`import evil_module`, gets `import mylib`). The *derivation* is wrong:
`root_folder_name` is a directory name (`source_loader.py:452`: basename
of the relative path), which is not the import name in a common class of
distributions:

| dist / folder | real import | emitted today | verdict |
|---|---|---|---|
| `pillow` | `PIL` | `import pillow` | wrong |
| `beautifulsoup4` | `bs4` | `import beautifulsoup4` | wrong |
| `scikit-learn` | `sklearn` | `import scikit-learn` | wrong **and** invalid Python |
| `opencv-python` | `cv2` | `import opencv-python` | wrong **and** invalid |

No `isidentifier` check exists, so hyphenated folder names emit
syntactically invalid Python. In the "ready to use" model of §1 the
import line *is* the payload, so this rises from cosmetic to critical.

Crucially, the fix is not a better guess: the package tree we indexed
*contains* the top-level modules. `local_module_names` already computes
them (§2.9).

### 3.4 G4 — C++ `include` / `link` are model guesses stamped as verified

`indexer/install_spec.py:527 _build_cmake` keeps
`raw["import_snippet"]` verbatim while stamping
`verification=VERIFICATION_MANIFEST`. The manifest gate only proved
"CMakeLists.txt exists and every command starts with `cmake`" — it says
nothing about whether `#include "geom/shape.hpp"` is the right path.
Because the *include* is what a C++ agent needs most, this is the
weaker half of the pair precisely where it matters.

The same asymmetry as G3, mirrored: for pip the derived field is
distrusted and guessed badly; for cmake the guessed field is trusted.

### 3.5 G5 — no version-skew signal

`PackageRecord.version` is a commit SHA for remotes and
`_local_version` for locals. Nothing version-shaped reaches the agent.
If site-packages holds 1.3.0 and the index was built from 1.2.0, the
agent writes against a signature that no longer exists and fails at
runtime — a silent wrong answer, the worst kind. Cheap to prevent:
expose `version` on the fetch payload and let the agent compare (it has
shell access).

### 3.6 G6 — the `stripped` fallback is a dead end

When validation fails, `strip_to_manifest_card`
(`install_spec.py:281`) returns:

```
method="custom", commands=[], import_snippet="",
prerequisites=["... consult pyproject.toml at the package root ..."],
verification="stripped"
```

The agent is told to consult a file, but the MCP surface has two tools
and neither can fetch a manifest. Revision C fixes this incidentally (the
manifest becomes addressable); Revision A must at minimum make the
message honest, and Revision B may expose the manifest text inline.

### 3.7 G7 — remote packages cannot serve source (superseded)

Today `github`-origin packages resolve to a viewer URL only (§2.5).
Revision C supersedes this: text is served from the index.

Note the residue: index-served text may be *stale* relative to the
installed library. That is a genuine new risk introduced by Revision C
and is handled by §9/R4.

---

## 4. Revision A — surface what already exists (smallest useful step)

Goal: the agent can go from `symbol_id` to "here is the import, here is
how the library was meant to be present" with no new tool and no new
indexing work.

### 4.1 Changes

1. `SourceFetcher.fetch` attaches a `package` block (§1.2) built from
   the package record it already loads at fetcher.py:107. `install_spec`
   is serialized via its existing `to_dict()` (records are
   `to_dict`-capable via `_Record`), under the key `provisioning`.
2. `src/ai_librarian/query/fetcher.py` gains a small private builder,
   e.g. `_package_block(package)`; keeps the public surface unchanged.
3. `mcp/server.py`: `_SERVER_INSTRUCTIONS` and the
   `fetch_symbol_source` tool description mention that the payload now
   includes how to reference and provision the library. (Tool *signature*
   unchanged — no new parameters, no new tool.)
4. `verification` is passed through verbatim. When it is `"stripped"`,
   `commands` is empty; the agent must be able to tell "no commands" from
   "unknown" — the field is preserved and its meaning documented in the
   tool description.

### 4.2 Explicitly not in Revision A

* no change to `search_library` results (keeps them cheap);
* no fix to `install_spec` generation (that is B);
* no source blobs (C);
* no new MCP tool.

### 4.3 Files touched

| File | Change |
|---|---|
| `src/ai_librarian/query/fetcher.py` | add `_package_block`, attach to result |
| `src/ai_librarian/mcp/server.py` | tool description + instructions text |
| `tests/python/test_sourcing.py` (or existing fetcher test module) | new cases |

### 4.4 Trust note (must be decided before this ships)

`InstallSpec` is built by an LLM from **untrusted file contents**, then
re-verified: deny-rules on commands (`_DENY_TOKENS`), manifest
cross-checks, loud strip on doubt. That is the right posture for
*display*. If an agent receives `commands`, it may **execute** them, so
the threat model shifts from "misleading documentation" to "agentic
command execution". Consequence for this plan:

* `verification` **must** be on the wire next to `commands`, always;
* the plan does not add any tool that *executes* commands;
* the terminology change (`provisioning` = precondition, not action)
  should be reflected in the tool description so a model does not read
  `pip install …` as an instruction to run.

Ruling needed: §12/Q1.

---

## 5. Revision B — correct and honest import/include/link

Goal: `import_snippet` becomes a *derived fact about the parsed tree*
where possible, and an explicitly *labelled guess or unknown* otherwise.

### 5.1 B1 — Python import name from the tree, not the folder

Replace the `import {root_folder_name}` derivation with a function of
the parsed file list:

* Collect top-level module anchors for the package using the existing
  `PythonAdapter.local_module_names` over every indexed `.py` path.
* Determine the import root:
  1. `src/` if `<root>/src/` exists and contains at least one `.py`
     (src-layout is dominant and the name is unambiguous);
  2. else an explicit `packages`/`package-dir` declaration from
     `pyproject.toml`/`setup.py` when present;
  3. else the tree root.
  (This ordering is open — §12/Q4.)
* Emit `import <top-level-package>` where the name comes from the anchors
  (directory-derived, identifier-checked), **never** from
  `root_folder_name` when the two disagree and the anchors are
  trustworthy.
* Guard: if the derived name is not a valid identifier, or if the anchors
  are ambiguous (e.g. multiple unrelated top-level packages in one tree),
  do **not** emit an invalid import — downgrade to `origin: "unknown"`
  and let the manifest card carry the reason.

`origin` for this path is `"derived"`.

### 5.2 B2 — C++ include from the file path

The include string is a fact about the file we parsed:

* take the symbol's `relative_path`;
* compute the include-root-relative chain via
  `CppAdapter.local_module_names` (§2.9), which already knows the
  `<pkg>/include/<chain>` convention;
* emit `#include <chain>` with `origin: "derived"`.

This replaces the current pass-through of `raw["import_snippet"]` and
needs no LLM round.

### 5.3 B3 — link target: facts first, guess last

Difficulty acknowledged (session question: *"guessing include string and
library targets might be tricky, what are you thinking?"*). The answer is
to separate three tiers and label them, never to silently promote a
guess.

| Tier | Source of truth | `origin` / `verification` |
|---|---|---|
| build file | `find_package(X)`, `project(X)`, exported target names from `install(TARGETS ... EXPORT ...)` / `ALIAS` | `manifest` |
| derived | include path from the parsed tree (B2) | `derived` |
| model | the LLM's proposal | `unverified` — labelled on the wire |

Extraction needed in `_read_cmake`: `add_library(<name> ...)`,
`install(TARGETS <name> ... EXPORT <set>)`, `add_library(<alias> ALIAS
<target>)`, and the namespace prefix implied by the export set. Then the
conservative statement the agent gets is either:

```
"link": {"cmake": "foo::foo", "origin": "manifest",
         "derived_from": "CMakeLists.txt#add_library+install(EXPORT)"}
```

or, when CMakeLists is absent or unparsable:

```
"link": {"cmake": null, "origin": "unknown",
         "note": "package has no build manifest; link target unknown"}
```

### 5.4 B4 — runtime command from `[project.scripts]`

Distinct from "how to call a function": how does the developer *run* the
tool the library installs. `_read_pyproject` already parses the TOML;
extract `[project.scripts]` and carry it as
`invocation: {command: "python -m pkg", derived_from:
"pyproject.toml#[project.scripts]"}`. Only if `console_scripts`
actually exists — never invent one.

### 5.5 B5 — evidence documents

`build_evidence` (`install_spec.py:540`) already reads pyproject `[project]
dependencies`, setup.py `install_requires`, `setup.cfg`, vcpkg, conan
(~lines 236–296). Add **execution/invocation and target evidence** to
that set (`[project.scripts]`, `entry_points`, `add_library`,
`install(EXPORT)`) so the LLM's proposal is checked against more truth
and `_validate_and_build` can verify rather than pass through.

### 5.6 B6 — manifest fallback becomes actionable

For `verification == "stripped"`, choices:

* (a) inline the manifest text (bounded) into the package block — then
  the "consult pyproject.toml" note is achievable;
* (b) keep the note and add the manifest's `relative_path` so the agent
  can `read_file` it (works only for `local:` packages);
* (c) say plainly `"unknown"`.

Recommendation: (b) for local, (c) for remote-until-C-lands, (a) after C.
Ruling: §12/Q2.

### 5.7 Files touched (Revision B)

| File | Change |
|---|---|
| `src/ai_librarian/indexer/install_spec.py` | `_build_pip` derivation, `_build_cmake` tiering, `strip_to_manifest_card` |
| `src/ai_librarian/indexer/source_loader.py` | `_read_cmake` targets, `_read_pyproject` scripts |
| `src/ai_librarian/models.py` | `InstallSpec` gains `import_roots`, optional `link`, `invocation`, and an `origin`/confidence field |
| `tests/python/test_install_spec_generation.py` | new cases per §10 |

---

## 6. Revision C — self-contained source in the index

Goal: resolve any indexed symbol's text from the index alone, keyed by
`(package_id, relative_path)`.

### 6.1 Schema

Following the reviewer's model: *"instead of reading REL_PATH from some
FS root - or github - we query the index with REL_PATH and uncompress
the binary data into text."*

Mirror the existing `kv_filestamp` convention, whose keys are
`<package_id>:<relative_path>` (`sqlite_store.py:509` comment and
`parse_stage.py:338`):

```
kv_file(key TEXT PRIMARY KEY, blob BLOB NOT NULL)
  key  = "<package_id>:<relative_path>"
  blob = zlib-deflated UTF-8 text    (or a marker: generated/too-big)
```

Also store manifests with the same key scheme (they are relative paths at
the package root, and Revision B wants them addressable):

```
kv_file("<package_id>:pyproject.toml") -> text
```

Candidate keys are enumerated in `_MANIFEST_FILES`
(`source_loader.py:217`) — but see §9/R6 (storing README is a
volume *and* injection-surface decision).

### 6.2 Store seam

Per `storage/base.py`, the seam is KV-shaped and the future backend is
expected to be non-SQL. Therefore:

* add `CAP_SOURCE_BLOB = "source_blob"` to
  `src/ai_librarian/storage/base.py`;
* add `IndexStore.get_file(package_id, relative_path)` (returns
  decompressed text or `None`) and `put_file(...)`;
* `SQLiteIndexStore.CAPABILITIES` gains `CAP_SOURCE_BLOB`;
* unsupported backends keep raising `UnsupportedCapabilityError` — the
  consumer must degrade, not fail.

`SourceFetcher` already tolerates `"url"` and `"unavailable"`
locations, so the new path is additive: prefer
`source_location: "index"`, fall back to today's ladder.

### 6.3 Write path

`parse_stage.py` already has `source_text` in hand per file (§2.8) — the
natural write point, inside the same transaction style used for
`filestamp`. Manifests are not in `file_texts`; they must be persisted
from the loader/`build_evidence` side.

### 6.4 Risks this revision introduces

* **Unity-build duplication (must measure first).** `cpp_adapter`
  deliberately emits pseudo-files for `#include`d `.cc` parts. Symbol
  snapshots would duplicate; whole-file blobs widen that from symbols to
  bytes. Measure total stored bytes on `scripts/e2e2/demo_repo_cpp`
  *before* fixing the schema — this number decides traffic (§12/Q6).
* **Staleness (new).** Index text can age relative to the installed
  library, where today `source_location="local"` reads the live file.
  Mitigation: prefer `local` read when the file still exists and its
  content hash matches `kv_filestamp`; use the blob otherwise; expose
  which one was used.
* **Size / abuse.** Cap per-file bytes and total per-package bytes at
  index time and fail loud; skip generated/minified files using the same
  extension routing that picks adapters today; do not decompress
  unbounded input on read.

### 6.5 Migration

`_SCHEMA_VERSION` is 1 (`sqlite_store.py`). Adding a table is additive
(`CREATE TABLE IF NOT EXISTS`, as today). Existing stores simply lack
`kv_file` rows → `get_file` returns `None` → today's ladder runs
unchanged. A `--reindex` path repopulates. No destructive migration.

---

## 7. Revision D — small, cross-cutting

### 7.1 D1 — `indexed_version`

Add `version` (and, when set, `repo_url`/`repo_subpath`) to the `package`
block. No new field on any record — the data is already on
`PackageRecord`.

### 7.2 D2 — `source_location` vocabulary

New value `"index"`, documented in the tool description. Keep
`local`/`url`/`unavailable` for compatibility.

### 7.3 D3 — multiple libraries per file

Reviewer: *"In complex libs there might be more than one library
including it ... list all."* Design consequence:

* `interpretation` and `link` are **lists** when the package legitimately
  exposes several targets (multiple `add_library` in one CMake project;
  several importable modules in one distribution).
* Source-of-truth order: explicit build-file declarations first, then
  derived-from-path, then a single de-duplicated set.
* Never synthesize combinations (e.g. product of includes × libraries).

This is deliberately the last revision because it is a shape decision
that should be made with real packages in hand, not guessed in advance.

---

## 8. Decision log (what was settled during the session)

| # | Decision | Status |
|---|---|---|
| 1 | `ai_librarian` is **not** for investigating the current codebase; it is for "this capability already exists, use it instead of hand-writing it". Existing agent tools (grep/read/outline) keep their job. | settled, reviewer |
| 2 | The agent's environment is pre-provisioned ("ready to use"); `InstallSpec` is a **precondition**, not an instruction to execute. | settled, reviewer |
| 3 | `parameters_desc` is **not** added to the wire — `fetch_symbol_source` already returns the docstring and source, so it is redundant. `SymbolMetadata` unchanged. | settled, §3.2 |
| 4 | Package-level data attaches to `fetch_symbol_source` only; `search_library` stays lean. | settled, §1.2 |
| 5 | The index should be **self-contained**, storing source keyed by `(package_id, relative_path)`, compressed, and serving it instead of re-reading a root or cloning GitHub. | settled, reviewer |
| 6 | Include strings and library targets must not be *guessed* into a "verified" field; tier them and label them. | settled, §5.3 |
| 7 | Store files, not per-symbol snapshots (symbols share files). | proposed, §6.1 — needs ratification |
| 8 | Revision order A → D, with C's schema gated on measurement. | proposed, §12/Q6 |
| 9 | The `install_spec` trust model (untrusted input, deny-rules, strip-on-doubt) is *not* relaxed; `verification` always travels with `commands`. | settled, §4.4 |

---

## 9. Risk register

| # | Risk | Mitigation |
|---|---|---|
| R1 | Agent **executes** surfaced install commands | `verification` always adjacent; terminology = precondition; no execute tool |
| R2 | Wrong `import` line makes the library unusable → agent rewrites the wheel (the exact failure we are preventing) | derive from tree (§5.1), validate identifier, downgrade to `unknown` rather than emit invalid Python |
| R3 | Wrong `#include` / link target → link error → same outcome | tier + label (§5.3); "unknown" is an acceptable answer |
| R4 | Stale index text vs installed library | prefer live local read when hash matches; expose which source was used; `indexed_version` |
| R5 | Store bloat (unity builds, vendored trees, datasets) | measure first (§9 note below), per-file and per-package caps, generated-file skip |
| R6 | Storing `README`/docs imports an injection surface into the index | decide whether docs are stored at all; if so, store as *evidence only*, never rendered as instructions |
| R7 | Added fields inflate the two-tool payload | package block is one small object per fetch, not per search hit |
| R8 | Tool-surface creep | **no new MCP tool in any revision** — every change lands on the existing two |

Measurement gate for R5: run the C++ demo repo
(`scripts/e2e2/demo_repo_cpp`) and record source bytes total, deflated
bytes, and the unity-build duplication factor, *before* `kv_file` lands.

---

## 10. Test plan

Constraints that apply: 2-space indent, Google-style Python,
`.style.yapf` via `format_file`, Ruff clean, and **tests must not touch
`_`-prefixed internals**. `tests/python/test_install_spec_generation.py`
already has to be exercised through public functions only; keep that
style.

### Revision A
* `fetch_symbol_source` on a `local:` package includes `package`
  block with `provisioning` populated from the store.
* `fetch_symbol_source` on a package with `install_spec=None` (not yet
  generated) omits or nulls the block without raising.
* `search_library` results are **unchanged** (regression guard: exact
  key set).
* `verification` value is passed through for each of
  `manifest`/`unverified`/`stripped`.

### Revision B
* pip: tree with `src/pkg/__init__.py` → `import pkg`; tree with hyphen
  in folder name and no trustworthy anchor → `origin: "unknown"`, no
  invalid snippet.
* pip: the existing security test still passes — a model-proposed
  `import evil_module` is never trusted.
* pip: ambiguous multi-top-level tree → downgrade, not a guess.
* cmake: `add_library(foo ...)` + `install(TARGETS foo EXPORT ...)` →
  `link.cmake == "foo::foo"`, `origin == "manifest"`.
* cmake: CMakeLists present but no target → `origin: "unknown"`, no
  fabricated target.
* cpp: include path derived from `include/foo/bar.h` matches the
  adapter's chain.
* `[project.scripts]` present → `invocation` populated; absent → absent
  (not invented).
* `stripped` card surfaces an actionable pointer (§5.6 choice).

### Revision C
* Round-trip: index a file, drop the source root, `fetch_symbol_source`
  still returns text via `source_location: "index"`.
* A store written before `kv_file` existed still serves via the old
  ladder (no migration crash).
* Backend without `CAP_SOURCE_BLOB` degrades to today's behaviour.
* Per-file cap: an oversized file is skipped at index time with a
  logged reason; retrieval returns `unavailable`, not a crash.
* Compression is lossless for non-ASCII/UTF-8 text.

### Revision D
* `version` present in the `package` block.
* Multi-target package → `interpretation`/`link` are lists, de-duplicated.

### Cross-cutting — dev constraints

These apply to **every** revision (A–D) and to any test or scratch code
that lands in the repository. They are the house rules, not suggestions.

#### C1 — No Python type annotations, no `dataclasses`

**No type annotations anywhere, and no `@dataclass`.**

This is a standing project policy, not a preference of this plan. It is
already encoded in tooling and must not be relaxed by any revision:

* `pyproject.toml` `[tool.ruff.lint] ignore` carries the four
  annotation-only pyupgrade rules with the reasons spelled inline:
  `UP006` (*"annotations-free code keeps typing-free builtins by
  design"*), `UP007`, `UP035`, `UP045`.
* The `UP` ruff subset is deliberately *"non-annotation subset;
  annotation rules are not enabled"*.
* Verification: `src/` contains **zero** `from typing import`,
  **zero** `import typing`, and **zero** `@dataclass` uses.

Consequences for this plan:

* Records are hand-written plain classes inheriting `_Record`
  (`models.py:99`), and stay that way. `_Record`'s docstring already
  explains the reasoning (*"Plain classes, not namedtuples"*); that
  reasoning is not reopened here.
* Any **new** record introduced by Revision B (`InstallSpec` extras,
  link/invocation records) or Revision C (`kv_file` descriptors) is a
  plain class + `_NESTED_RECORDS`/`_RECORD_LISTS`/`_TUPLE_LISTS`
  declaration, exactly like the existing ones. Do not reach for
  `@dataclass`, `TypedDict`, `NamedTuple`, `total_ordering`, or
  `attrs`.
* No `->` return annotations, no parameter annotations, in production
  code **or** in tests.
* Do not silence anything with `# noqa`, `# type: ignore`, or a new
  ruff ignore entry to work around this rule. If a rule genuinely
  conflicts, raise it for a ruling instead (matches the standing "never
  add Ruff annotations without asking" instruction).
* `mypy`/`pyright` are not part of the workflow; do not introduce them.

**Sanctioned exception.** The MCP tool functions may carry type
annotations: the MCP SDK derives each tool's JSON schema from the
registered function's signature, so annotations there are required
rather than stylistic. That is the only permitted annotation site in
the project, and it is not a precedent for the rest of the codebase.

#### C2 — Formatting and lint (unchanged, restated for completeness)

* Python: Google style, **2-space indent**, `.style.yapf`; run
  `format_file` with the `yapf` formatter on every touched file.
* C/C++ (the `cpp/` tree, if touched): `clang-format`, Google style,
  via `.clang-format`.
* Ruff clean before review. Never add a ruff suppression comment
  without asking first.

#### C3 — Process

* Tests must **not** reach into `_`-prefixed internals — public API
  only. This is why §10 is written against public functions
  (`fetch_symbol_source`, the install-spec public entry points).
* Show the **diff hunk by hunk with a per-hunk rationale** before any
  commit; the user reviews, and only then may anything be committed.
* **Never** amend or squash commits — it breaks remote history.
* No `Co-Authored-By:` trailers in commit messages.
* Full suite green before requesting review.

---

## 11. Non-goals

* No new MCP tool. The two-tool surface is a design asset (keeps the
  agent's tool-selection cheap and the context small).
* No change to `search_library`'s result shape.
* No transitive/hub dependency-graph queries — that is current-codebase
  navigation, explicitly out of scope (Decision 1).
* No execution of `commands` by the server.
* No "index my whole machine's site-packages" scanning; provisioning is
  the developer's job (see Q3).

---

## 12. Open questions for tomorrow

| # | Question | Why it matters | Recommendation |
|---|---|---|---|
| Q1 | Should `provisioning.commands` reach the agent at all, or only `verification` + `import_snippet`? | An agent may *execute* them (R1) | ship with `verification` adjacent and explicit "do not execute" wording; revisit if a client auto-runs |
| Q2 | For `verification == "stripped"`, inline the manifest, give its path, or say `unknown`? | G6 | path for local, `unknown` for remote, inline after C |
| Q3 | How far does "already available in the dev environment" stretch — does `ai_librarian` ever tell the developer to provision, or is it purely a discovery/verification tool? | Decides whether `commands` is content at all | pure discovery; provisioning documented out-of-band |
| Q4 | Python import root precedence: `src/` heuristic, or manifest-only, or tree root? | §5.1 | auto-detect `src/`, but **report the chosen root** in the payload so it is checkable |
| Q5 | Store `README`/docs as evidence, or only build manifests? | R6 injection surface + volume | manifests only; exclude README |
| Q6 | Rev C schema: gated on a measurement of the C++ demo repo? | R5 unity-build duplication | yes — measure, publish the number, then ratify §6.1 |
| Q7 | Do we fix G3 by derivation alone, or additionally verify a model-proposed import name against the manifest's declared modules? | fidelity vs cost | derivation first; model only as a last resort, labelled `unverified` |
| Q8 | Where exactly does the `package` block live — inside `fetch_symbol_source`'s result, or a separate `package` record fetched on demand? | R7 payload size | inside the fetch result |

---

## 13. Appendix — the artifact behind §2.7

`.chatty/scratch/show_agent_payload.py` (gitignored, not part of the
change set) seeds a store through the public `IndexStore` API and calls
`search_library_tool` / `fetch_symbol_source_tool` directly, printing the
exact JSON an MCP client receives, plus the store fields the tools drop.
It is reproducible and is the cheapest way to inspect any future change
to the payload shape. Delete at will; it is not referenced by tests.

Verification performed during the session:

```
$ git status --porcelain
                                  # empty: worktree clean, scratch gitignored
$ python3 .chatty/scratch/show_agent_payload.py 2>/dev/null
                                  # prints both payloads + dropped fields
```

No tracked file was modified. The only files created are this document
and the gitignored scratch script.
