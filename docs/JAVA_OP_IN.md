# Adding Java support — Operational Implementation Plan (JAVA_OP_IN)

> **Purpose of this document.** This plan was written at the end of a working
> session; the full conversation context is lost afterwards. Everything needed
> to implement Java support without re-discovering decisions is recorded here:
> architecture findings, exact touch points (file + symbol), design decisions
> and their rationale, sequencing, and test strategy. If anything contradicts
> the code, the code wins — but then update this document.

---

## 0. Context & decision history (read this first)

### 0.1 The ask

Add **Java** as a supported indexing language in ai_librarian.

### 0.2 Decisions already made (with rationale)

| # | Decision | Rationale |
|---|----------|-----------|
| D1 | **Extraction backend: javac Compiler Tree API** (`com.sun.source.*`), NOT tree-sitter-java | User explicitly worried that "tree-sitter first" shortcuts caused regret for other languages ("clunky to handle corner cases that more powerful parsers provide"). Java's hard parts (name resolution) are exactly where tree-sitter is weakest and javac's semantic pass is strongest. javac parses all modern Java grammar (records, switch expressions, sealed types) with zero grammar-lag risk. |
| D2 | **Worker model: spawned JVM child per parse** (libclang pattern), `WORKER_KIND = "java"` | javac API is only reachable from Java code. We spawn a small JVM process that reads a request and emits plain data — the same isolation shape as the clang/slang children. Parent never needs a JDK. |
| D3 | **Semantic pass, degrading gracefully**: run `parse()` + `analyze()` (Element bindings) when sources resolve; fall back to syntax-only extraction for unresolvable files | Semantic mode gives exact call edges via `Trees.getElement()`; javac recovers from errors, so a file with missing deps still yields declarations + imports. |
| D4 | **No Maven/Gradle dependency resolution** in v1 | We index source, not build a classpath. `-proc:none` (no annotation processing). Optional `-classpath` threading is listed as a future extension (§8). |
| D5 | **Import-root detection: package-declaration derived, with Maven/Gradle layout hints** | Java roots are mechanical: the `package a.b.c;` declaration *is* the root chain. Detect root dir by walking up until `package` matches directory path; use `pom.xml`/`build.gradle`/`src/main/java` presence as provenance evidence (`"manifest"` vs `"derived"`). |
| D6 | **One hunk at a time** (user instruction "ONE AT A TIME" when asked about batching decisions) | Each phase below lands as an independently reviewable, independently testable change. |

### 0.3 User's standing rules (apply to every phase)

* Show diffs per hunk with explanation before commit; **never commit without explicit approval**.
* **Never amend or squash** commits.
* Python: Google style, **2-space indent**; run `format_file` with **yapf** + repo `.style.yapf` config.
* C/C++ (the extractor `.java` file, if we style it): clang-format Google style.
* Validate with **Ruff**; never add `# noqa` / ruff-silencing comments without asking first.
* Tests must **not poke at `_`-prefixed module internals**.
* No `Co-Authored-By:` in commit messages.
* **NEVER reference documentation (docs/, JAVA_OP_IN.md, README) from within code** — no
  "see docs/JAVA_OP_IN.md" docstrings, no "per the plan" comments. Code and its docstrings
  must be self-contained; documents may reference code, never the reverse.
* **No silly/useless comments**: no banner/decorative comment blocks
  (`# ---------- SECTION ----------`, `# ===== ... =====`), no comment restating the next
  line (`# increment i` above `i += 1`), no "TODO: implement" stubs. Every comment must
  earn its place by explaining *why* — not *what*, and never just decorate.

---

## 1. Architecture findings (verified against the code this session)

These are the load-bearing facts. File paths are exact; symbol names are exact.

### 1.1 `java` already exists as a *tag* everywhere it matters

* `src/ai_librarian/models.py:240` — `LANGUAGE_TAGS = ("cpp", "go", "java", "js", "python", "rust", "sv", "ts")`. **No models.py change needed** (note: `go` is also in the tag set but has no adapter yet — Java and Go are in identical positions; this plan covers Java only).
* `models.py:255` — `LANGUAGES = LANGUAGE_TAGS`.
* Postgres FTS map already has java (verify when touching FTS, but no change expected).
* MCP server `Language` Literal already includes java (no change expected).

### 1.2 Registration is the single choke point

* `src/ai_librarian/parsing/language_registry.py`:
  * `AdapterRegistry` (line ~84), singleton `REGISTRY` (line ~138), `register_adapter` decorator (~168), `LanguageProfile`/`PROFILES` (~166–245), `canonical_languages()` and `adapter_classes()`.
  * `ensure_registered()` (lines ~251–285) — **the canonical import sequence IS the language order**. Current sequence: python, js, ts, cpp, rust, sv. Adding java appends to this; order is load-bearing (source loader picks primary language from first element that matches; tests pin the order).
  * Its module docstring (lines 16–21) spells out the add-a-language recipe.
* Registry is strict: duplicate language tag or extension claim raises at import time.

### 1.3 The adapter contract (`src/ai_librarian/parsing/base.py`)

`LanguageAdapter` (line 166) contract members a Java adapter must provide:

| Member | Kind | What Java needs |
|---|---|---|
| `LANGUAGE_NAME` | class attr | `"java"` |
| `EXTENSIONS` | class attr | `(".java",)` |
| `IMPORT_GROUPS` | class attr | `("java",)` — single group, like Rust. Imports recorded as written (`a.b.C`, `a.b.*`, static: `a.b.C.member`); the *bracket/quote distinction* C++ needs does not exist here. |
| `WORKER_KIND` | class attr | `"java"` (new value; see §1.4) |
| `DECLARED_FILE_ATTRIBUTION` | class attr | `True` — semantic javac backend knows where a declaration lives (mirrors C++) |
| `BUILTIN_ROOTS` | class attr | `("java", "javax", "jakarta", "jdk", "sun", "com.sun", "org.ietf", "org.jgss", "org.omg", "org.w3c", "org.xml")` — JDK packages; import gate KNOWN verdict |
| `MANIFEST_KINDS` | class attr | `("pom_xml", "gradle")` — check `config.example.yaml` / loader for exact manifest-kind vocabulary used for C++ (`("cmake", "conanfile", "vcpkg")`) and mirror naming style. If manifest kinds are keyed by filename in the loader, register `pom.xml`, `build.gradle`, `build.gradle.kts`, `settings.gradle`, `settings.gradle.kts`. |
| `__init__(package_root, parse_ctx=None)` | inherit | Base handles root binding + `detect_import_roots` call |
| `parse(files)` | static method | The batch entry point — returns `dict[str, ParseResult \| None]` (base.py ~line 290). Java: dispatch to spawned JVM child via `self.parse_ctx` (see §2.3). Per-file soft failure → `None` entry; missing JVM → raise `ParseError` (no fallback backend exists). |
| `detect_import_roots(package_root)` | static | D5 logic. Returns `(roots, origin)`; origin from `PackageRecord.FACT_ORIGINS` vocabulary (`"manifest"`, `"observed"`, `"derived"`, `"unknown"`). |
| `module_prefix(file_path)` | instance | For Java we mint **no dotted file-derived prefix** — qualified names come from class FQN (`com.foo.Bar.baz`). Return `""` (C++ precedent: names carry namespace, not file). Symbol naming: `fqn.Class.method`, `fqn.Class$Inner.method` (decide: use `.` for nested, not `$`, matching javac's `Element.getQualifiedName()` flattened; document the choice in the adapter docstring). |
| `is_builtin_import(raw_import, roots, system_dirs=None)` | static | True when first root ∈ `BUILTIN_ROOTS`. `system_dirs` ignored (JDK list is authoritative in-process). |
| `import_roots(raw_import)` | static | Root tokens for a raw import: strip trailing `.*`/`.member`; return `(first_segment,)` e.g. `import java.util.Map;` → `("java",)`; `import com.foo.Bar;` → `("com",)`. |
| `normalize_root(root)` | static | **Override the base!** Base lowercases + replaces `-`→`_` (documented wart). Java is case-sensitive: return `root` unchanged. Comment must note this deliberately diverges from base docstring. |
| `local_module_names(rel_path, package_root)` | instance | Java anchors are *package names*, not file paths: for `src/main/java/com/foo/Bar.java`, if root is `src/main/java`, contributes `com.foo` and `com.foo.Bar` (package + FQN as importable names). Phrase against `self.package_roots`. |
| `include_candidates(...)` / `resolve_file_relative(...)` | static | Java has no file-relative import grammar → leave default (returns `None`/empty). |
| `lane_key(raw_import)` / `owns_lane_key(...)` | static | Mirror Rust: `lane_key` returns the raw import's dotted root form (or `None` when not java-owned — Rust precedent at `rust_adapter.py:135/141`); verify exact semantics from `base.py:498+` (lane_key docstring) and `RustAdapter` before writing. |
| `search_api_query(...)` | method | Check Python/Rust precedent (base.py:508) — likely "qualified name minus last segment" for docs search. Mirror Rust. |
| `session_import_groups(raw_imports)` | classmethod | Base default (`base.py:518`) iterates `IMPORT_GROUPS`; Rust overrides (`rust_adapter.py:292`) only for group-key shape. Java: likely no override needed — verify at implementation time. |
| `normalized_serialization(node, source)` / `normalized_hash` | classmethod | tree-sitter-node based in base. **Java is not tree-sitter**, so normalization happens in the JVM: the extractor emits an already-normalized serialization string per symbol (see §2.2 spec), and the adapter overrides these two methods to hash/return that precomputed string carried on the extraction record. Mirror how the cpp adapter handles non-tree-sitter normalization (check `cpp_adapter.py` for its approach before writing). |

`ParseResult` (base.py:641): `symbols, module_imports, module_header=None, backend="tree_sitter"`. Java passes `backend="javac"` (adapters own routing policy string; upper layers never branch on it — base.py docstring rule).

`ParseContext` (base.py:107): the bag handed to adapters — `texts` (`{rel: str}` pre-read), worker-dispatch wiring, session cache dir, manifests, `record_outcome(outcome)` folding `resolve_events`/`tus_parsed`/`files_covered` accumulators. Java child outcomes feed `record_outcome` exactly like clang/slang do.

### 1.4 Worker plumbing (the libclang pattern — copy this shape)

* `src/ai_librarian/parsing/proto.py` — wire contract; all types are picklable namedtuples. Key: `ParseRequest` (has fields `package_root, files, defines, sv_inc…` — read the full file before extending), `ParseOutcome` (symbols, resolve_events, tus_parsed, files_covered, parse_time_s), `ParseFailure(reason, detail)`, `Reply(outcome|failure)` union, helpers `success()`/`failure()`. **Module must stay importable without libclang/pyslang — and without a JDK.**
* `src/ai_librarian/parsing/worker.py` — child side. Outline: `serve` (38), `_run` (62) → dispatches on `request.backend` (`"slang"` → `_run_slang`, else `_run_clang`), `_build_backend` (130, lazy clang import), `serve_loop` (110, persistent children via ParseWorkerPool), `main` (137, debug entry `python -m ai_librarian.parsing.worker request.pickle`). **Add a `backend == "java"` branch + `_run_java` mirroring `_run_slang`'s lazy-import shape.**
* `src/ai_librarian/parsing/executor.py` — parent side, spawns one fresh child per `ParseRequest` (`_child_main` imports `worker.serve`). Heartbeat protocol: child sends `("hb", done, batch_files)` tuples on the pipe before the final Reply. Persistent pool: `src/ai_librarian/parsing/pool.py` (`ParseWorkerPool`, `_PoolWorker.lease/release`, `serve_loop`). Java should ride both paths unchanged — they are backend-agnostic once `_run` dispatches.
* `src/ai_librarian/indexer/parse_stage.py`:
  * `_slang_available()` (line 39) — capability probe via `find_spec` on `adapter_cls.SESSION_MODULE` (parent never imports the backend — isolation rule). Add parallel `_jdk_available()` probing the JDK **binary** (`shutil.which("java")` + version floor check), or better: a class attr `SESSION_PROBE` callable/constant on the adapter so the stage stays generic. Decide at implementation: simplest is checking `adapter_cls.SESSION_MODULE` works for both (sv uses module name; java uses `"java"` sentinel meaning "probe `java` on PATH").
  * Line ~455: `WORKER_KIND` routing — `None` → in-process; `"clang"` needs `self._clang_session`; `"slang"` → `_slang_available` check raising `IndexingError` with install hint. Add `"java"` branch: probe JDK, raise `IndexingError("java indexing requires a JDK (java 17+ on PATH): install openjdk-17-jdk-headless …")` when missing.
  * Line ~554 comment: worker crash / unusable backend → soft per-language failure path already exists; Java inherits it.

### 1.5 Downstream stages — expected zero-touch (verify, don't assume)

The design rule "downstream stages iterate IMPORT_GROUPS/registry, never hardcode languages" (base.py IMPORT_GROUPS docstring; gate_stage.py:101 `for group in adapter_cls.IMPORT_GROUPS`) means:

* `src/ai_librarian/indexer/gate_stage.py` — iterates `IMPORT_GROUPS` (line 101): no change expected.
* Websearch lanes — iterate registry/profile; Java profile provides classification.
* Source loader / primary-language selection — uses canonical order; appending java is safe.
* **Do grep-verify** `python|cpp|rust` literal sets in `src/` when implementing each phase (searched this session: no per-language hardcoding found outside the registry + tests).

### 1.6 Profile precedent (`register.py` per language)

`src/ai_librarian/parsing/rust/register.py` (72 lines) is the closest template:
module docstring explaining the language's classification philosophy → `_RUST_KNOWN_CRATES` frozenset → `RustProfile(LanguageProfile)` overriding `classify_module(module_root)` (strip lane prefix `len("rust:")` → KNOWN/UNLISTED) + `known_modules()` classmethod → bottom: `from ...rust_adapter import RustAdapter  # noqa: E402` + `register_adapter(RustAdapter)` (adapter import LAST — pure-data profile binds first; adapter lazily pulls heavy deps).

`cpp/register.py` shows the C++ known-modules list includes system headers because libclang can't distinguish; **Java does not have this problem** (javac knows exactly which symbols come from the JDK), so the Java profile's `_JAVA_KNOWN_MODULES` should cover only *notable third-party frameworks* a docs snapshot can answer about (e.g. `com.google`, `org.apache`, `org.springframework`, `io.netty`, `org.junit`, `com.fasterxml.jackson`...) — decision D-list: **start minimal (empty or tiny), extend review-gated later**, matching rust's "curated allowlist covers toolchain-adjacent" philosophy but Java's builtin answer is `BUILTIN_ROOTS` on the adapter, not the profile.

### 1.7 Tests that will break and must be updated

* `tests/python/test_language_registry.py`:
  * line 32: `set(languages()) == {"python", "js", "ts", "cpp", "rust", "sv"}` → add `"java"`.
  * line 34–35: ordered list + `canonical_languages() == ("python", "js", "ts", "cpp", "rust", "sv")` → append `"java"`.
  * line 37: `set(PROFILES.language_names()) == {"python", "cpp", "js", "ts", "rust"}` → add `"java"` (sv has no profile — base `LanguageProfile` fallback; test at line ~74–79 pins that fallback behavior: `profile_for_language("sv") is LanguageProfile`).
* `tests/python/test_scope_manifest.py:139` uses `"sv"` primary language — unrelated, untouched.
* No other test hardcodes the full language set (grepped this session).

### 1.8 Test-file precedents to mirror

* `tests/python/test_parsing_rust.py` / `test_parsing_js.py` — in-process adapter tests (fixtures: `_package`, `_symbol` helpers).
* `tests/python/test_parsing_cpp.py` — worker-backed semantic tests; **`tests/python/test_parse_pool.py` has `_clang_available()`** (module-level capability skip) — mirror as `_jdk_available()`: skip entire java worker tests when no JDK on PATH.
* Worker protocol tests: `tests/python/test_parse_pool.py` (spawn/isolation invariants: `_run`, `_outcome`, `_request` helpers, worker classes with `is_alive/terminate/join`).

---

## 2. The design: Java extractor

### 2.1 Component layout (new package)

```
src/ai_librarian/parsing/java/
  __init__.py            # package docstring only
  register.py            # profile + adapter registration (rust template)
  java_adapter.py        # JavaAdapter(LanguageAdapter)
  jvm_backend.py         # parent-side driver: build ParseRequest→JVM invocation,
                         #   run/monitor JVM child, decode JSON reply → ParseOutcome
  java_extractor.java    # standalone JVM-side extractor (single-file source program)
```

`java_extractor.java` runs as `java java_extractor.java` (JDK 11+ single-file source launch; **pin JDK 17+** for records/switch support in parsed sources and `com.sun.source` stability). It:

1. Reads the request from **stdin**: JSON `{"package_root": ..., "files": [...], "texts": {...}}` (texts inline to avoid re-reading; size guard for huge packages → spill-to-tempfile mode documented in code).
2. Runs `ToolProvider.getSystemJavaCompiler()` → `JavacTask.parse()` + `analyze()` with `-proc:none`, `--release` unset (accept whatever level).
3. Walks `CompilationUnitTree`s with `TreeScanner`; emits per-symbol records and per-file imports.
4. Writes the reply to **stdout** as one JSON document, heartbeats as `{"hb": {...}}` lines interleaved (or heartbeat bytes on a separate fd — decide at implementation; simplest: heartbeats on stderr as JSON lines, final reply on stdout).
5. Never writes outside its temp dir; crashes → nonzero exit → parent records `ParseFailure`.

**Why JSON-on-stdio rather than pickled proto:** the JVM cannot speak Python pickle; the adapter converts both directions. Keeps `proto.py` types untouched (they remain the parent↔Python-worker contract; the JVM is one hop deeper: Python worker `_run_java` → JVM subprocess). 

**ALTERNATIVE (rejected, note kept for history):** spawn the JVM directly from the adapter (`jvm_backend.py` calls `subprocess` itself, bypassing `worker.py`). Rejected because it bypasses heartbeat/liveness/timeout machinery the executor provides, and the pool's spawn-isolation invariants. Follow the clang/slang route.

### 2.2 What the extractor emits (per symbol)

Mirror `ExtractedSymbol` (models.py:566) field-for-field as JSON keys:
`symbol_id` (via `make_symbol_id` convention — parent recomputes; child emits name/kind only — verify `make_symbol_id` at models.py to confirm parent-side ID minting), `name` (FQN-dotted), `kind` (class/interface/enum/record/method/field/constructor — map to the project's symbol-kind vocabulary used by ExtractedSymbol; read `models.py` ExtractedSymbol + C++ walker's kinds for the exact set), `relative_path`, span (`start_line/end_line`, 1-based; match existing adapters' coordinate convention), `signature` (/javac `Trees.getOriginalSignature`-ish rendering), `doc` (leading `/** */` via `DocCommentTree` — same data other adapters put in docstrings), `calls` (resolved callee FQNs or raw names), `normalized_serialization` (string).

**Normalization spec for `normalized_serialization`** (contract from base.py docstring: formatting-only edits must not change the hash; token edits must):
emit a canonical S-expression of the symbol's body: kind, ordered child tokens with whitespace/comments stripped, identifier names preserved, string literals preserved as escaped content, line breaks collapsed. Implement in the extractor as a `TreeScanner` producing that text; adapter hashes it with sha256 (`normalized_hash` override).

Imports per file: written form preserved (`java.util.List`, `com.foo.*`, `static java.lang.Math.max`) into `ModuleImports` under group `"java"` (models.py:492 ModuleImports — read its field shape).

### 2.3 Parent-side flow (`java_adapter.parse`)

1. Group `files` (all `.java` in the package; caller already scope-filtered).
2. Route through `self.parse_ctx`'s worker dispatch (same entry C++ uses — read `cpp_adapter.parse` (cpp_adapter.py ~line 33–75) for exact call shape: `parse_ctx` exposes the spawn/pool invocation returning `ParseOutcome`s; Java reuses it with `backend="java"`).
3. One batch = one JVM run (whole-package javac pass). Files javac reports unparseable → `None` entries + recorded soft failure. Whole-run failure (no JVM, JVM crash) → raise `ParseError` (per base.py contract: "fundamentally unusable backend").
4. Fold outcome into `parse_ctx.record_outcome(...)`; convert `ParseOutcome.symbols` → per-file `ParseResult(backend="javac")` dict.

---

## 3. Phase plan (each phase = one commit-sized, reviewable change)

> Land in order; each phase leaves the tree green (`pytest tests/python` + `ruff check src tests`).

### Phase 0 — Spikes (no commit, scratch only)
* [ ] Confirm a JDK is available / install: `apt-get install -y openjdk-17-jdk-headless` (or 21). Record the exact version in this doc once chosen: **JDK: ________**.
* [ ] Prototype `java_extractor.java` in `.chatty/scratch/`: parse 2–3 Java files (one with records, one with static imports, one with a syntax error) → print JSON. Verify: declarations, imports incl. static/wildcard, resolved calls via `analyze()`, doc comments, error recovery.
* [ ] Measure: does `analyze()` need a classpath to resolve `String.length()`? (Expect: JDK-only symbols resolve with no classpath; project-internal cross-file resolution works when all package files are in the batch — this validates D3/D4.)

### Phase 1 — Extractor program (JVM side)
* [ ] `src/ai_librarian/parsing/java/java_extractor.java` implementing §2.1/§2.2.
* [ ] Golden fixtures: `tests/python/fixtures/java/` — small repo with: package layout, nested classes, interfaces, enum, record, static+wildcard imports, a call graph across files, one file with a deliberate parse error.
* [ ] Test: subprocess round-trip test in `tests/python/test_java_extractor.py` — skipped when `_jdk_available()` is False (mirror `_clang_available` in `tests/python/test_parse_pool.py`).
* [ ] Style: clang-format Google style for the `.java` file (repo `.clang-format` exists — check whether it needs a Java-aware variant or works as-is; if not, style manually and note it).

### Phase 2 — Wire contract extension
* [ ] `proto.py`: extend `ParseRequest` with whatever java needs (likely nothing beyond `backend` + `files` + texts transport decision — texts are big; decide inline-texts vs temp-dir-of-files. Read how clang passes file *paths* — the child re-reads from disk. Java should do the same: pass paths, child reads. Simpler and avoids giant pickles.)
* [ ] `worker.py`: `_run` dispatch + `_run_java` (lazy import of `jvm_backend`).
* [ ] `parse_stage.py`: `"java"` branch at line ~455 routing + capability probe (§1.4) + error phrasing with install hint.
* [ ] Tests: extend `tests/python/test_parse_pool.py`-style coverage for the java branch (skipped without JDK); verify parent never imports JDK-dependent code (assert `find_spec`-style isolation like existing tests do for clang).

### Phase 3 — Adapter + profile + registration
* [ ] `java/java_adapter.py` implementing every contract row of §1.3. Heavy attention: `normalize_root` override (case-sensitivity!), `detect_import_roots` (D5: package-declaration walk + manifest provenance), `module_prefix` → `""`, `local_module_names` → package/FQN anchors.
* [ ] `java/register.py` with `JavaProfile` (minimal `_JAVA_KNOWN_MODULES`, §1.6) + `register_adapter` at bottom.
* [ ] `language_registry.py`: append `from ai_librarian.parsing.java import register as _java_register` to `ensure_registered()` — **decide position**: append after `sv` (canonical order becomes python, js, ts, cpp, rust, sv, java) OR alphabetical slot. **Decision: append at the end** — order is load-bearing (primary-language selection) and appending is the least-surprising change; note it in the commit message.
* [ ] Update `tests/python/test_language_registry.py` pins (§1.7).
* [ ] `tests/python/test_parsing_java.py`: roots detection, module naming, import roots/normalization, builtin classification, lane keys — in-process tests that mock/stub the worker seam (no JDK needed for these), following how rust tests stub. No `_`-internal poking (user rule) — stub at the public `parse` seam or use fixture packages through the public parse entry.

### Phase 4 — End-to-end
* [ ] `tests/python/test_parsing_java.py` e2e section (JDK-gated): full package through `ParseStage` → symbols, call edges, imports, package roots recorded with correct provenance.
* [ ] `scripts/e2e` demo: check `scripts/e2e/demo_repo/` — optionally add a java mini-project mirroring `pkglab/` style.
* [ ] Docs: README language table + `config.example.yaml` if it enumerates languages (grep to confirm).
* [ ] Full suite: `pytest tests/python`, `ruff check`, `format_file` yapf pass on new/changed Python.

### Phase 5 — Polish / fast-follows (explicitly deferred)
* Maven/Gradle `-classpath` threading for better cross-library call edges (needs manifest parsing of dependencies).
* `JavaProfile` known-modules enrichment (review-gated, per rust philosophy).
* Incremental/persistent JVM warm pool if per-package JVM boot (~0.5–1s) shows up in profiles.
* Go (same tag-but-no-adapter situation as Java — separate effort).

---

## 4. Risks & open questions

| Risk | Mitigation |
|---|---|
| `com.sun.source` API drift across JDK versions | Pin JDK in docs + CI; extractor code targets LTS (17/21); CI probe skips java tests when absent, so an unpinned local env degrades gracefully. |
| JVM boot cost per package (worker pool reuse helps only if JVM persists per Python worker) | Accepted for v1 (D6); persistent JVM-in-worker is Phase 5. |
| Huge packages → stdin/stdout JSON bulk | Pass file *paths* not texts (Phase 2 decision); extractor reads from disk. Cap + document. |
| `analyze()` resolution gaps for cross-project deps | Degrades to syntax-tier gracefully (D3); call edges become name-based only for unresolved callees. |
| `WORKER_KIND="java"` value colliding with future meanings | It's a plain string dispatch; no enum anywhere. Fine. |
| Tests must not poke `_` internals (user rule) | Stub at public seams; use fixture packages; JDK-gating via module-level helper (public test helper, allowed — `_clang_available` precedent is a test-module function, not a module-internal poke). |

**Open question carried from session:** whether `session_import_groups` needs a Java override — resolved during Phase 3 by reading `base.py:518` + `rust_adapter.py:292` and matching the group-key shape.

**Open question:** does the repo's `.clang-format` produce acceptable Java style? Checked in Phase 1; if not, format manually (clang-format supports Java with `Language: Java` section if needed).

---

## 5. Verification checklist before declaring done

- [ ] `ensure_registered()` includes java; `canonical_languages()` ends with `"java"`.
- [ ] Registering a `.java` file routes to `JavaAdapter` (extension claim test).
- [ ] `WORKER_KIND` routing: missing JDK → clear `IndexingError` with install hint; present JDK → spawned JVM parse succeeds.
- [ ] Fixture repo: symbols (class/interface/enum/record/method/field/ctor), spans 1-based, FQNs, doc comments, imports incl. static/wildcard, call edges (resolved where analyzable).
- [ ] Import gate: `java.util.*` → KNOWN via `BUILTIN_ROOTS`; project-internal import → LOCAL via `local_module_names`; third-party → external lane.
- [ ] `normalize_root` preserves case (no lowercase collision).
- [ ] Package roots published with provenance (`"manifest"` when pom/gradle found, else `"derived"`).
- [ ] `pytest tests/python` fully green; `ruff check src tests` clean; yapf formatting applied.
- [ ] Registry-order test pins updated; no `# noqa` added beyond the established `register.py` bottom-import precedent (`# noqa: E402` there mirrors every existing language module — that one is convention, not a new silencing).
- [ ] This document updated with any deviation + the pinned JDK version.
