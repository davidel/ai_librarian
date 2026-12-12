# MORE_FIXES — Multi-language packages, then environment installs

Status: Parts A and 1b, C.1, Part B phases 1–2, the configure-env lever,
and the fidelity fixes are implemented and committed (`3fa40d6`,
`530b34d`, `9863f9f`, `f83c227`, `f5d9170`, `3b0ec87`, `f392745`;
chaining/discovery fixes `da3d74d`, `e2e2`, `e2b9946`, `658aafd`).
Latest live validation (`profile_lib-ng22.db`, configs
`config-ng22.yaml`, logs `auto-index-ng22-{cold,warm}.log`): cold
`local:dcpl` 2276 cpp symbols (2 deferred, exit 2) and cold
`github:davidel/fast_tree` 155 symbols (117 cpp + 37 python + 1
`::PyInit_fast_tree_pylib` counted in cpp; `languages=['python','cpp']`),
warm fast_tree 155 symbols with 145 fresh skips, exit 0, no parse-child
crash. The web provider finder (websearch + LLM extraction to the
closed `{method, name, url}` schema, gated solely by the existing
`install_policy: auto` — no new config knob) is implemented. The
CMake build method (git clone → templated cmake configure/build to
`cmake/<name>` under the env root) closes the `find_package` gap and
is gated by a separate `build_policy: never|manual|auto` opt-in
(default `never`), since it executes upstream build code; vcpkg/
conan build methods remain deferred.
`tools/superproxy` was
extracted to the standalone PyPI package `superproxy` 0.3.0 and the
vendored tree dropped (`ea144ff`); ai_librarian couples to it only via
HTTP (`:9400`, handler names, `/healthz`), bound as the opt-in extra
`superproxy = ["superproxy>=0.3"]` — deliberately not in main deps and
not in the `dev`/`all` umbrellas. The ng22 re-validation also found
and fixed an environment fault that had shadowed the correct libclang
(see C.2); several C.2 symptoms recorded under the fault engine no
longer reproduce. The C.2 re-probe is complete (see C.2):
generation-layer dangling paths are live but no longer degrade
parses for fast_tree under ng22; the fix candidate is re-scoped as
optional hardening.

The preceding status paragraph continues the historical record:
environment folder for missing dependencies — config surface,
installer (git/deb/rpm/wheel templated `shell=False` argv), source-env
consumption (B.4.1) and discovery stages 1–2. Found by code reading
before the first real run: the CMake reader captured
`FetchContent_Declare` names but never their `GIT_REPOSITORY` URLs,
so `auto` could propose only nameless providers and a git download
of e.g. `dcpl` was impossible; the reader now records
also records `declared_repositories` (name → stated URL) and discovery proposes
git with that exact URL (`658aafd`). Real-world validation
completed live (fresh store, `install_policy: auto`, `fast_tree`
over its GitHub URL): the program cloned `dcpl` into the env
folder from the address read out of `fast_tree`'s CMake and
indexed both packages in one `auto-index` run — after two
boundary fixes the live run forced (`e2b9946`: exported verdict
keys are language-tagged, `lanes.py` owns the conversion, adapters
own root extraction; `da3d74d`: discovery re-resolves
unresolvable roots post-acquisition and queues hits; wheel
staging no longer leaks empty package roots). Remaining fidelity
Phase 2 (B.4.2 header-env) implemented and committed (`f5d9170`):
environment-folder header dirs feed libclang parses as `-isystem`
(discovered across the apt/rpm extracted trees and provider
checkouts), cross the spawn boundary on `ParseRequest.include_dirs`,
fold the dir set into the `flags_schema` cache tag, and publish
into the gate's `system_include_dirs`. Live validation (fresh
store, pybind11 + Eigen pre-provisioned under `env/src`, same
auto-index` flow): `fast_tree` cpp symbols 278 → 294 — in that
probe context (DB flags with a resolvable `Python.h`)
`PYBIND11_MODULE` expanded through the real headers
(`PyInit_fast_tree_pylib`, `pybind11_init_*`) — while verdicts and
dependency edges hold (pybind11 was already KNOWN by compiler
fallback; env headers feed parsing, not indexing). (Later live runs
under the shadowed libclang-18.1.1 environment showed this does not
hold in general — see the rewritten C.2; the ng22 re-validation does
not reproduce the degradation, so the scratch-path question is open
for re-probe, not settled either way.) Remaining
fidelity gap at that point: heuristic flags persist and provider
*fetching* for KNOWN-classified roots (e.g. pybind11) still needs
operator pre-provisioning, since acquisition fires only on
unresolvable roots. The configure-env lever then implemented and
committed (`3b0ec87`): env-folder providers feed the CMake configure
subprocess — `FETCHCONTENT_SOURCE_DIR_<NAME>` per declared repository
present under `src/`, plus a generated stub-config prefix (one
`<name>Config.cmake` per `src/` child `add_subdirectory`-ing the
source tree; raw checkouts ship `*.cmake.in` templates, never usable
configs) on `CMAKE_PREFIX_PATH`. A Step-0 probe against the real
trees showed FetchContent-only, `-D<name>_DIR` and bare-prefix levers
all fail while the stub prefix succeeds; the lever is manifest/env-
driven for any package, inert with no env root, and degrades softly
to heuristic flags on any configure failure. Live validation (fresh
store `profile_lib-phase3b.db`, same `auto-index` flow): configure
succeeds (27-entry compile DB), `fast_tree` dep-edges 29 → 40,
`dcpl` unchanged (1208 symbols / 478 edges), symbol names clean
under real TU context. Two pre-existing extractor traits DB-mode
flags expose — NOT lever defects — surfaced on the phase3b
comparison: (1) local variables emit as symbols per parse context,
so heuristic header-TU parses multiplied them (220 normalized-name
losses, mostly locals — index pollution that DB mode trims) — FIXED
by the locals filter (`is_function_local` semantic-parent check in
both walks; committed `f392745`); (2) macro-generated definitions
recorded the macro spelling under the shadowed engine
(`::PYBIND11_MODULE` instead of `PyInit_fast_tree_pylib`; likewise
`TEST` ×6 in phase3e/phase3f stores) — not reproduced in the ng22
store, where `::PyInit_fast_tree_pylib` is present and no
`::PYBIND11_MODULE` junk symbol exists (see C.2). The earlier guess
("the walk trusts `cursor.spelling` with no macro-expansion name
resolution") was wrong; whether generation-layer path dangling was
the cause, a contributing factor, or incidental under the fault
engine is exactly what the C.2 re-probe must settle. Phase 3
(stage-3 naming oracle implemented; the CMake build method closed
the `find_package` gap behind its own `build_policy` opt-in, while
vcpkg/conan build methods remain evidence-gated).

Goal: make mixed-language packages (e.g. a Python package whose native
extension is C++, like `fast_tree`) index **all** of their languages, and
later let missing dependencies be installed into a user-chosen
"environment folder" instead of the system, so libclang and the gate can
see their real headers/sources.

Conventions inherited from the project:

* Google Python style, 2-space indent, yapf (`.style.yapf`), Ruff-clean.
  No silencer comments without asking.
* **No typing annotations and no dataclasses** in this codebase (enforced
  by `tests/python/test_module_hygiene.py`): record types are hand-written
  `_Record` subclasses; namedtuples only at process boundaries
  (`parsing/proto.py`). This plan follows that rule.
* Tests exercise public behavior only — never `_`-prefixed internals.
* Diff is shown hunk-by-hunk with rationale before any commit; never
  amend/squash; no `Co-Authored-By:`.

---

## Part A — Multi-language packages (priority 1)

### A.0 Current state (verified)

* `PackageRecord.language` is a single scalar string
  (`src/ai_librarian/models.py`, `PackageRecord`; validated by
  `validate_language`). Symbols already carry their **own** `language`
  (`SymbolMetadata.language`), which is what search filters on
  (`sqlite_store.py` `symbols.language` column).
* `indexer/source_loader.py:_detect_language(package_root, manifests)`
  returns exactly one language: decisive manifest first (via
  `_MANIFEST_KINDS_BY_LANGUAGE`, built from each adapter's
  `MANIFEST_KINDS` — Python `pyproject`/`setup_py` before Cpp
  `cmake`/`conanfile`/`vcpkg`), else extension-census winner.
* `_derive_package_facts(package_root, manifests, language)` branches on
  that single language to compute `import_roots`, `cmake_targets`,
  `script_names`.
* Consumers of `package.language`:
  * `indexer/parse_stage.py`: `_session_parse` early-returns unless
    `package.language == "cpp"`; the hard-fail guard is
    `package.language == "cpp" and clang_session is None`.
  * `indexer/gate_stage.py`: `adapter_for_language(package.language)` and
    its `IMPORT_GROUPS` drive classification; `lane_root(raw,
    package.language)` keys websearch lanes.
  * `indexer/summarize.py`: `_web_context_for` filters lanes by
    `lane_language(root) != package.language`; `_build_member_metadata`
    stamps every symbol with `language=package.language`.
* Per-file parsing is **already** extension-based
  (`parsing/base.py:get_adapter(rel)`), so mixed trees already parse
  file-by-file; only the package-level decisions above are single-lane.
* `ExtractedSymbol` carries **no** language field; per-file language is
  re-derived from the extension downstream (`indexer/graph.py`).
* SQLite: `packages.language TEXT NOT NULL`; `upsert_package` writes the
  column plus a `kv_package` JSON blob (`extra`). No schema migration
  mechanism exists beyond the `meta` key/value singleton.
* Existing test `test_python_manifest_outranks_cmake_presence`
  (`tests/python/test_source_loader.py:541`) pins the current
  Python-beats-CMake ranking — semantics change deliberately here.

### A.1 Detection: `_detect_languages()` returns all languages

In `indexer/source_loader.py`:

1. Rename/extend `_detect_language` → `_detect_languages` returning a
   **tuple of canonical tags in registration order** (PythonAdapter
   first, then CppAdapter — same iteration order as
   `_MANIFEST_KINDS_BY_LANGUAGE` today):
   * **Manifest rule:** every language whose `MANIFEST_KINDS` intersect
     the scanned manifest kinds is included. (`fast_tree`: pyproject +
     setup_py + cmake → `("python", "cpp")`.)
   * **Census rule (only when no manifest matched any language):**
     every language whose extension census is **non-zero**. Today the
     census takes the max; instead return all languages with count > 0.
     Rationale: per-file parsing is extension-dispatched anyway, so a
     stray `.py` in a C++ tree or `.cc` in a Python tree is already
     being parsed — detection should describe reality, not crown a
     winner. (Noise guard: census already walks the same ignored dirs
     as the rest of the loader.)
   * If nothing matched: same `SourceLoadError` as today.
2. Keep a thin `_detect_language`-compatible shim only if call sites
   need it during the transition; final state: no single-language
   helper remains (Ruff will flag dead code anyway).
3. Update both call sites in `source_loader.py` (local + remote load
   paths) to pass the tuple through.

### A.2 Model: `PackageRecord.languages` (primary kept for compat)

In `models.py`:

1. Add field `languages`: tuple of canonical tags, validated element-wise
   with `validate_language`, non-empty, no duplicates; add `"languages"`
   to `_TUPLE_LISTS` so `_Record` serialization round-trips it
   (same mechanism as `import_roots`/`cmake_targets`).
2. Keep `language` as the **primary** tag = `languages[0]`, same
   validation as today. `language` remains the value written to the
   `packages.language` column (see A.6), so existing stores and readers
   keep working untouched; `languages` rides in the KV blob (`extra`)
   and in `to_dict`/`from_dict`.
3. Constructor stays backward-compatible for existing callers/tests:
   accept `languages=None` → defaults to `(language,)`; when both are
   given, require `languages[0] == language` (raise `ValueError`
   otherwise). `_check_language` gains the tuple check.
4. `_replace_install_spec` (`cli.py`) rebuilds records via
   `type(package)(**{**vars(package), ...})` — verify the new field
   flows through `vars()` automatically; add coverage in
   `test_package_record_validations` / `test_wire_models_survive_pickle_roundtrip`.

### A.3 Facts derivation is per-language, merged

`_derive_package_facts(package_root, manifests, language)` →
`_derive_package_facts(package_root, manifests, languages)`:

* `import_roots`: merge the Python derivation **iff** `"python" in
  languages` (today's code path unchanged otherwise).
* `cmake_targets` / `cmake_origin`: merge **iff** `"cpp" in languages`
  (today's CMake scan unchanged).
* `script_names`: merged from all manifests regardless of language
  (today's behavior; scripts are language-agnostic metadata).
* `<x>_origin` fields only claimed when their language participates.

### A.4 Parse stage: clang session when C++ participates

In `indexer/parse_stage.py`:

* `_session_parse`: run the whole-package libclang session when
  `"cpp" in package.languages` (instead of `package.language == "cpp"`).
  Non-C++ files in the tree keep going through the per-file
  extension-dispatched loop as today.
* Hard-fail guard: if `"cpp" in package.languages` and no clang session
  is available, raise (same message/behavior as today) — a package that
  declares C++ and cannot get libclang must not silently degrade to
  structural parsing. Python-only packages are unaffected.
* Compile-DB flag resolution already keys off the package root/files;
  no change needed beyond the two guards above.

### A.5 Gate stage: classify every participating language

In `indexer/gate_stage.py` (and `indexer/import_gate.py` only if a seam
requires it):

* Iterate over `package.languages`; for each, use
  `adapter_for_language(language)` and its `IMPORT_GROUPS`
  (`("python",)` / `("cpp_local", "cpp_system")`) to classify that
  language's imports. The verdict ladder
  (`ImportGate.classify(raw_import, language)` — local → indexed →
  known → external) is already language-parameterized; lanes are
  already language-tagged (`indexer/lanes.py:lane_root`), and
  `websearch_stage.py` already handles mixed lane keys.
* Websearch lane keys: `lane_root(raw, language)` per origin language
  (today: `package.language`).
* The `package.language == "cpp"` special cases in the gate (system-dir
  handling) become `"cpp" in package.languages` checks scoped to the
  C++ import groups.

### A.6 Summarize: per-symbol language from its file's adapter

In `indexer/summarize.py`:

* `_build_member_metadata`: `language=` comes from the symbol's own
  file — `get_adapter(symbol.relative_path)` → its `LANGUAGE_NAME` —
  falling back to `package.language` when the extension is unregistered
  (should not happen for parsed files, but keeps the record valid).
* `_web_context_for`: lane filter compares `lane_language(root)` against
  per-symbol/per-file language instead of the package scalar, so a C++
  symbol in a mixed package still receives its `cpp:` websearch digests
  and a Python symbol does not.
* `SymbolMetadata.language` validation unchanged (still one canonical
  tag per symbol — correct by construction once stamped per-file).

Note: `ExtractedSymbol` deliberately does **not** gain a language field;
extension dispatch already answers "which language is this file" at every
stage that needs it, and re-deriving avoids a second source of truth
across the parse-child wire (`parsing/proto.py` stays untouched).

### A.7 Persistence: no migration needed

* `packages.language` column keeps storing the primary tag (A.2);
  existing rows read back with `languages == (language,)`.
* `languages` persists inside the `kv_package` blob (`extra`) via
  `_Record.to_dict`; `get_package` reconstructs it. Older blobs without
  the key default to `(language,)` on load.
* `symbols.language` is already per-symbol — search/SQL filters need no
  change. `upsert_package`/`delete_package` otherwise untouched.

### A.8 Tests (public behavior only, no `_` poking)

New/updated in `tests/python/test_source_loader.py`:

* Mixed tree (pyproject + setup.py + CMakeLists.txt + `.py` + `.cc`
  files) loads as `languages == ("python", "cpp")`,
  `language == "python"`, `cmake_targets` and `import_roots` both
  populated. (Replaces the ranking pin in
  `test_python_manifest_outranks_cmake_presence` — update that test's
  expectation and docstring to the new multi-language contract.)
* Manifest-less mixed tree (only sources): census returns both
  languages present.
* Single-language trees unchanged (Python-only → `("python",)`;
  CMake-only → `("cpp",)`).
* Unknown tree still raises `SourceLoadError`.

`tests/python/test_models.py`:

* `PackageRecord` with `languages=("python", "cpp")` validates and
  round-trips through `to_dict`/`from_dict` and pickle; mismatched
  `language` vs `languages[0]` raises; duplicate/empty/unknown tags
  raise; legacy dict without `languages` loads as `(language,)`.
* `_replace_install_spec` preserves `languages`.

`tests/python/test_storage_sqlite.py`:

* Package round-trip preserves `languages`; legacy row (primary only)
  reads back as a 1-tuple.

`tests/python/test_indexer_pipeline.py` (or the stage test module):

* Mixed package: gate classifies both the Python imports and the C++
  `cpp_local`/`cpp_system` includes (verdict map contains both
  language-tagged keys); an unresolvable C++-only include lands in a
  `cpp:` websearch lane while Python imports resolve normally.
* Mixed package with clang session available: C++ files go through the
  session path (libclang-accurate symbols present with
  `language == "cpp"` on the persisted `SymbolMetadata`), Python files
  persist with `language == "python"`; a targeted search filtered by
  `--lang cpp` returns only the C++ symbols.
* Mixed package with C++ present but clang unavailable: hard failure
  (existing guard semantics), Python-only package unaffected.

Regression: full suite green; the previously-failing census/ranking
expectations updated as above. Run yapf + Ruff on every touched file.

### A.9 Out of scope for Part A

* No change to adapters, wire protocol (`parsing/proto.py`), query
  engine, MCP server, or search CLI (`--lang` already takes one tag and
  that's correct per-symbol).
* No language *override* CLI/config knob (detection becomes honest
  instead of overridable). Revisit only if a real tree misdetects.

---

## Part B — Environment folder for missing dependencies (priority 2)

### B.0 Design rules (non-negotiable)

* **`.chatty/scratch/...` is a local-only convention and must never
  appear in shipped config/defaults/code.** The env root is a *user*
  setting (config file or CLI flag) defaulting to **disabled**. Nothing
  in the repo may hardcode scratch paths.
* Out of the box: `install_policy` defaults to `never` — zero behavior
  change for existing users (today's websearch lane / fail-fast semantics
  preserved).
* **Identification and installation are separate.** Discovery (B.5)
  proposes a provider — repo URL, apt name, pip name — in three stages
  of decreasing confidence (declared manifest deps → deterministic
  index lookup → websearch+LLM naming oracle). A deterministic
  installer *validates* the proposal (identifier syntax, exists in the
  named index — `apt-cache show` / `dnf repoquery` / pip index / git
  URL host allowlist reuse) and executes only its own templated
  commands with `shell=False` and argv lists. The LLM's job ends at
  naming `(method, name/url)` — it returns **no command text**, and no
  shell text sourced from a web page or an LLM is ever executed. (The
  "install into a given folder" flag is rendered by our templates, not
  rewritten into an extracted command by the LLM.)
* Prefer methods that execute **nothing upstream**: git clone,
  `apt-get download` + `dpkg-deb -x`, `dnf download` + `rpm2cpio|cpio`
  extract, `pip download`/wheel unzip. Build-based methods (vcpkg,
  conan, CMake install) are explicit opt-ins, phase 2.
* Failure contract matches the codebase: any env problem warns and
  degrades to today's behavior; it never hard-fails a run (except
  existing fail-fast policies, which stay unchanged).
* Budgets still apply: env discovery counts against the same
  auto-index/search caps; nothing installs unboundedly.

### B.1 Config surface (pattern: `config/defaults.py` → `config/materialize.py` → `Config`)

New section, all keys optional with safe defaults:

```yaml
environment:
  root: ""            # user-chosen directory; "" = disabled
  install_policy: never   # never | manual | auto
```

* `defaults.py`: `DEFAULTS["environment"] = {"root": "", "install_policy": "never"}`.
* `materialize.py`: new `_materialize_environment(raw, environ)` following
  the `_materialize_websearch` pattern (validate policy enum; root
  resolved to an absolute path when set; relative roots resolved
  against CWD — document in config docs, not code comments).
* `model.py`: `Config.environment_root` (str, `""` when disabled) and
  `Config.environment_policy`.
* CLI: `--env-root PATH` / `--env-policy {never,manual,auto}` flags on
  `index`/`auto-index` overriding config for that run (same override
  style as existing flags). Redaction: root path is not a secret; no
  change to `redacted_dict` needed beyond including the section.
* Tests in `test_config.py`: defaults, override, invalid policy raises,
  empty root = disabled. CLI fixture updates in `test_cli.py`.

### B.2 Layout under the env root (operator-chosen, e.g. `~/.cache/ai-librarian-env`)

```
<root>/
  src/<provider-name>/        # git clones / unpacked wheels & sdists (source-first)
  apt-root/usr/include/...    # dpkg-deb -x extracts (headers only needed)
  rpm-root/usr/include/...    # rpm2cpio extracts
  vcpkg/installed/x64-linux/  # phase 2, opt-in
  .env-manifest.json          # install records (see B.4)
```

* `src/` is added to the effective `source_lookup_paths` for the run
  (in-memory composition in `cli.py` where `_discover_externals` already
  reads lookup roots) — **not** written back to any config file.
* `apt-root`/`rpm-root` trees: contrib `usr/include`, `usr/lib/<triple>`
  etc. exactly as extracted by `dpkg-deb`/`cpio` — no rewriting.

### B.3 Installer (`indexer/env_install.py`, new module — plan sketch, no annotations/dataclasses)

Public surface (hand-written classes, no dataclasses):

* `EnvInstaller(root, policy)` with `ensure(provider) -> EnvEntry|None`:
  checks `.env-manifest.json` first (skip what's present), else installs
  via the method-specific templated command, records the entry
  (provider name, method, resolved version/at-source-ref, paths,
  timestamp, command argv used) and returns it. Any failure logs a
  warning and returns `None` (degrade).
* Methods — the closed enum shared with discovery (B.5 stage 3's
  schema): `git | deb | rpm | wheel` (phase 1), plus build-based
  methods (phase 2, below). Discovery names the method + package/url;
  the installer renders the argv. Templates (phase 1, all
  download+extract — no upstream code executes):
  * `git`: `git clone --depth 1 <url> <root>/src/<name>` — URL must pass
    the existing clone-host allowlist logic from `source_loader`.
  * `deb`: resolve name via `apt-cache show` (must exist), then
    `apt-get download <pkg> <deps...>` in a staging subdir under the
    env root and `dpkg-deb -x` each `.deb` into `<root>/apt-root`.
    Dependency closure via `apt-cache depends --recurse --no-recommends`
    filtering to library packages; `-dev` packages carry the headers.
  * `rpm`: `dnf download --resolve --downloaddir=<root>/rpm-pkgs <pkg>`
    then `rpm2cpio <file> | cpio -idmv` in `<root>/rpm-root`.
  * `wheel`: `pip download --no-deps -d <root>/wheels <pkg>` then unzip
    into `<root>/src/<name>` (pure-Python wheels = readable source;
    compiled extensions are ignored by the indexer anyway).
* Build-based methods (phase 2, only with `install_policy: auto` **and**
  a per-tool opt-in flag): `vcpkg install --x-install-root=<root>/vcpkg
  <ports>`; `conan install` with `--output-folder`; CMake
  `--install-prefix`. These execute upstream build scripts — never
  default-on, regardless of which discovery stage named them.
* Policies:
  * `never`: installer never runs; env root still usable read-only if
    the operator pre-populated it manually (dirs are just discovered).
  * `manual`: installer runs only for providers the operator named via
    CLI/config (explicit list), never from discovery proposals.
  * `auto`: installer may run for a discovered provider (B.5 stages
    1–3) after validation, subject to budgets
    (`auto_index_max_packages`, package cap).

### B.4 Consumption — how the env actually helps

1. **Source env (main mechanism):** `env/src` joins the run's lookup
   roots, so the existing machinery does the rest unchanged:
   `resolve_external_source` finds the provider source,
   `auto-index` (`_discover_externals` → `_index_one`) indexes it, and
   later packages see it as INTERNAL via the indexed-name ladder
   (`ImportGate` indexed rung). Summarize prompts then carry real API
   summaries instead of websearch digests.
2. **Header env for libclang (phase 1, C++ only):** when a C++ project
   participates (Part A), header dirs under `apt-root`/`rpm-root`
   (`usr/include`, `usr/include/<triple>`, `usr/lib/gcc/.../include` —
   discovered by walking the extracted tree for `include/` dirs) are:
   * appended to the heuristic wrapper argv in
     `parsing/clang_plan.py:_wrapper_args` and the per-file parses in
     `parsing/clang_ng_backend.py:parse_tu` (explicit `-isystem` flags —
     env vars like `CPATH` do **not** reach libclang through the
     spawned child reliably, so argv is the contract);
   * threaded through `ParseRequest` (`parsing/proto.py`) as an extra
     tuple field so the isolated child applies them identically;
   * folded into the clang cache key via a new `flags_schema` value
     (e.g. `"env1"` appended when env headers are active) so warm caches
     from header-less degraded runs are not wrongly reused
     (`parsing/clang_cache.py:_cache_key` already partitions on it);
   * published to the gate as `system_include_dirs` additions, so
     includes resolvable from the env classify KNOWN (no websearch
     storm) — using the existing `_probed_system_include_dirs` seam in
     `parse_stage.py`.
3. **Python packages (classification/discovery only — stated plainly):**
   our Python parsing is tree-sitter static analysis; nothing imports
   target code and `sys.path`/`PYTHONPATH` are never consulted. Installing
   a Python package therefore buys Part B.4.1 (source gets indexed) and
   nothing else. Docs/config comments must not oversell `PYTHONPATH`.

### B.5 Discovery: how a needed provider is found (three stages)

**Trigger.** A root that survives the full gate ladder — local →
file-relative → indexed → registry-known → system-include probe →
`source_lookup_paths` probe — and ends up `IMPORT_EXTERNAL_UNRESOLVABLE`.
Discovery never fires for KNOWN/INTERNAL roots. Execution point: the
deferred-retry loop of `_run_auto_index` (`cli.py`), which already
reads persisted per-package verdicts (`pkg:{id}:imports`) to find
externals; env acquisition slots in as "provider acquisition" before
the consumer package is retried.

**Stage 1 — declared dependencies (highest confidence, no web).**
Manifest readers already parse `declared_dependencies`
(`source_loader.py:ManifestInfo`) deterministically — pyproject/
setup.py (`install_requires`), CMake (`find_package`,
`FetchContent_Declare`), conan `[requires]`, vcpkg — and
`install_spec.py` already merges them into `InstallSpec`; the gate
simply never consults them. Cross-check each UNRESOLVABLE root
against the package's declared deps: `#include <dcpl/...>` ↔
`FetchContent_Declare(dcpl GIT_REPOSITORY ...)`; `import foo` ↔ `foo`
in `install_requires`. A match yields a trusted, operator-authored
provider name plus usually the method (FetchContent URL → `git`;
`find_package(Foo)` → deb/rpm/vcpkg name; pip spec → `wheel`). No
search, no LLM. *Correction (found before the first real run):* the
CMake reader captured the `FetchContent_Declare` **name** but never
the `GIT_REPOSITORY` URL, so stage 1 could match `dcpl` yet propose
a git provider with no address to clone from — the installer rightly
declines address-less git providers, which made `auto` useless for
exactly the FetchContent case this stage exists for. The reader now
also records `declared_repositories` (name → stated URL, first
declaration wins) on `ManifestInfo`, and discovery proposes `git`
with that exact URL on an exact name match; name-only declarations
keep the stage-2 probe behavior unchanged. *Second correction
(found by the first live run):* persisted verdict keys are the
exported, language-tagged form (`cpp:dcpl/threadpool.h`), and
env discovery fed them into a generic root tokenizer — every root
was rejected as an invalid provider name and nothing downloaded,
silently. Design rule now enforced in `lanes.py`
(`verdict_key`/`split_verdict_key`): bare spellings live inside a
language boundary (adapters, `classify`, adapter-owned root
extraction via `import_roots`); everything exported to generic
code carries its language tag. The gate stage produces tags
through `verdict_key`; `cli` discovery and env acquisition strip
them through `split_verdict_key` and dispatch root extraction to
the language adapter. The generic tokenizer is deleted.

**Stage 2 — deterministic index lookup by root name.** No declaration
matched (or none exists). Resolve the root name itself in the host's
native index — existence checks only, no downloads yet:

| Root shape | Lookup | Success → method |
|---|---|---|
| `boost/...`, `Eigen/...` | `apt-cache show libboost-*-dev` / `dnf repoquery` (rarely reached: registry-known roots verdict KNOWN first) | `deb`/`rpm` extract |
| `import requests`, `import yaml` | pip index name resolution | `wheel` |
| `fmt/...`, `spdlog/...` | curated header→package map (registry-adjacent table) | `git` |
| anything | provider source already under a lookup root | no install — classification only |

Validation: identifier syntax (`^[A-Za-z0-9][A-Za-z0-9._+-]*$`); index
existence (`apt-cache show` / `dnf repoquery` / pip index / git host
in the existing clone allowlist); resolved version recorded in
`.env-manifest.json`.

**Stage 3 — websearch + LLM naming oracle (`auto` policy only) —
IMPLEMENTED in this commit.** Only when stages 1–2 fail. The query asks how to install, but its
results are consumed as *naming evidence*, never as instructions:

* **Search:** `how to install {language} {pkg}?` (`{root} C++ library
  github` is an acceptable variant template). Reuses the existing
  provider chain, budgets, and TTL cache of the websearch stage.
* **Fetch** the top 1–2 hits (`fetch_url`, char-capped like the
  existing lane).
* **LLM extraction with a closed schema** — mirroring
  `INSTALL_SPEC_PROMPT` + `validate_api_summary` (`llm/prompts.py`,
  `indexer/websearch_stage.py`): strict JSON
  `{"method": "git|deb|rpm|wheel", "name": "...", "url": "..."}` with
  a validator requiring a non-empty name/url and a method in the
  enum. **There is no `cmd` field.** The prompt forbids commands,
  flags, script URLs, and index-url overrides; invalid replies fail
  validation, degrade, and are never retried into execution.
* **Deterministic re-verification** identical to stage 2 (syntax,
  host allowlist, index existence). The proposal is logged
  (`.env-manifest.json`) with its resolved identity.
* **Templated install** from `EnvInstaller`'s own argv tables into the
  env root (B.3): `--target`/`--install-prefix`/`dpkg-deb -x` dest are
  rendered by us, not extracted or LLM-rewritten. Download+extract
  methods execute no upstream code.
* **Retry:** with the provider present, the deferred consumer package
  re-runs through the existing auto-index loop; the root now resolves
  INTERNAL (source) or KNOWN (header dir). Any failure at any step
  degrades to today's behavior (websearch digest or missing-deps
  error) — the env path never hard-fails a run.

**Policies.** `never`: no stage runs (today's behavior byte-identical).
`manual`: only operator-named providers, via stages 1–2 mechanics.
`auto`: stages 1–3, subject to budgets — identification searches count
against `max_searches_per_package`, installs against
`auto_index_max_packages`. A stage-3 "not found" outcome is cached
with TTL like websearch findings, so re-runs don't re-probe.

Implemented shape (this commit): `PROVIDER_SPEC_SYSTEM` /
`PROVIDER_SPEC_PROMPT` in `llm/prompts.py`; `validate_provider_spec`
plus `make_web_finder(gateway, web_searcher, fetch_url_fn)` and the
injectable `web_finder_fn(root, language)` seam in
`indexer/env_discovery.py`; `_acquire_env_providers` forwards the
finder only under `auto`, built in `_run_auto_index` / `_run_wave`
only when a gateway and searcher exist. The finder searches, fetches
the top hits through the guarded fetcher, extracts with
`chat_json(validate=validate_provider_spec)`, and re-validates;
non-git specs must still pass the existence probe in `propose()`.
No new config knob: `install_policy: auto` is the sole gate, reusing
the existing websearch policy/backends/budgets. Every failure
degrades to no proposal; empty search results spend no LLM call.

**Why not execute the extracted command?** Install pages are the
worst source class for verbatim execution (`curl | sh`, `sudo`,
`--break-system-packages`, third-party PPAs, `--index-url` mirrors),
and LLM extraction adds its own failure modes (hallucinated names,
wrong-distro conflation). The valuable output is the triple
`(method, name-or-url, env-root)` — small and validatable; our
templates lose nothing by generating the argv ourselves. This
mirrors the existing contract: `INSTALL_SPEC` is LLM-proposed,
deterministically re-verified, stored as metadata, and never
executed; `validate_api_summary` shows the closed-schema validator
pattern. Build-based methods (vcpkg/conan/CMake) run upstream build
scripts and stay phase-2 opt-in regardless of stage.

### B.6 Security posture

* Templated argv only, `shell=False`, fixed binary names resolved via
  `shutil.which` (missing binary → degrade with warning).
* Download+extract methods run no upstream code. Build methods run
  upstream build scripts and are phase-2 opt-in.
* Env root is operator-chosen; the tool never writes outside it (plus
  the existing scratch/cache conventions for staging downloads, which
  are cleaned or retained under the env root).
* No system state is touched: no `apt-get install`, no `pip install`
  into any interpreter, no `sudo` anywhere in this feature.

### B.7 Tests

* `test_config.py`: env defaults/overrides/validation (B.1).
* New `tests/python/test_env_install.py`: manifest skip-if-present;
  templated argv construction per method (fake runner injected — public
  surface only); validation rejections (bad names, missing binaries);
  failure → `None` + degrade. No real network/apt in tests: inject the
  command runner.
* Discovery (B.5): stage-1 declared-dep match resolves without network
  (FetchContent→git, install_requires→wheel); stage-2 index lookup
  hits/misses via injected index probes; stage-3 extractor schema
  validation — replies carrying a `cmd` field, script URLs, unknown
  methods, or empty names are rejected and degrade; stage-3 success
  flows through the same stage-2 re-verification before any install;
  budgets and not-found TTL caching honored.
* Pipeline-level: provider present under env `src/` resolves
  INTERNAL without network; env header dirs reach `_wrapper_args` and
  classify KNOWN in the gate; `flags_schema` changes when env headers
  are active (cache partition), identical when disabled.
* Regression: with `environment` unset (default), full suite behavior is
  byte-identical to today.

### B.8 Phasing

1. **B.1–B.4.1 + B.5 stages 1–2** config + installer (git/deb/rpm/wheel)
   + source env + declared-dep/deterministic discovery — the 80% case
   (`fast_tree` → `dcpl`-style discovery, no websearch involved).
2. **B.4.2** header env for libclang (argv + `ParseRequest` field +
   `flags_schema` + gate system dirs).
3. **B.5 stage 3** websearch+LLM naming oracle — implemented (gated by
   `install_policy: auto` only). The **CMake build method** (git clone →
   templated cmake configure/build into `cmake/<name>`) is implemented
   behind the separate `build_policy` opt-in; **vcpkg/conan build
   methods** remain deferred.

Part C tasks are independent and can land at any point (before, between,
or after Parts A/B) as their own small commits.

---

## Part C — Small fixes (independent, any time)

### C.1 `_MAX_RESPONSE_BYTES` env-overridable (DONE, env only)

Implemented env-only, per operator decision: the global is overridable
from the environment **only** — deliberately no config-file key, no
`Config.websearch` field, no constructor knob, no service threading.
A safety bound does not need a flag chain.

* `websearch/http.py`: `_MAX_RESPONSE_BYTES` is now
  `env_value("WS_MAX_RESPONSE_BYTES", int, 2_000_000)` (import-time,
  leaf `config/env.py` helper; malformed values fail loudly with
  `ConfigError`). `RequestsHttp.request` enforcement unchanged.
* Tests (`test_websearch.py`): subprocess probe driving the real
  `RequestsHttp` against a stub `requests` module — default cap
  rejects oversized bodies, raised cap accepts, lowered cap rejects,
  malformed env fails at import. Public behavior only; the global
  itself is never asserted on.

### C.2 Shadowed libclang engine + generated-DB scratch paths — RE-PROBED: dangling live, parses unaffected

Status: the symptoms below were recorded under a faulted environment
and do not reproduce under libclang-ng 22.1.4.2. The re-probe is
complete (below): generated-DB scratch-path dangling is real and
still live, but it no longer degrades parses for fast_tree under
ng22. No fix is designed or approved; the generation-layer fix
candidate is re-scoped as optional hardening, to be taken up only
with its own design note. The originally feared blast radius
(entry-point symbol, junk macro symbol, phantom verdict) did not
materialize under ng22; the severed python↔cpp bridge (zero
cross-language edges) remains open on its own terms.

#### Environment root cause (found and fixed, no code change)

All phase3e/phase3f-era evidence was produced under a stale
`libclang 18.1.1` (sighingnow lineage) whose files shadowed
`libclang-ng 22.1.4.2` in the same site-packages `clang/` tree:
hash-verified `RECORD` ownership attributed the shadowing files to
18.1.1, so `clang.__version__` and the loaded native library were
18.1.1 despite the ng22 wheel being installed (`pyproject.toml`
requires `libclang-ng>=22.1`; the backend pins the library via
`Config.set_library_file(_library_path())` in
`clang_ng_backend.py`, and the bindings check symbol presence only,
never version numbers — nothing failed loudly). The clang cache key
(`clang_cache.py:_cache_key`) fingerprints `clang.__version__`,
which read as `None` → `"unknown"` under 18.1.1, so caches written
by the two engines were indistinguishable until the fix.

Fix (environment only, verified): `pip uninstall -y libclang`
(18.1.1; `Required-by:` empty) + `pip install
--force-reinstall libclang-ng==22.1.4.2`. Afterwards
`clang.__version__ == "22.1.4.2"`, packaged files hash-match the
ng22 `RECORD`, `clang_getClangVersion()` reports `22.1.4`, and
caches written by 18.1.1 fail load cleanly
(`TranslationUnitLoadError`) and fall through to cold re-parse —
safe to leave in place. Decisive probe (subprocess-isolated,
`ulimit -c 0`): fresh save→load→walk of
`dcpl/include/dcpl/threadpool.h` under 22.1.4.2 OK (33 symbols;
deterministic segfault under 18.1.1), and a full session cold parse
(1978 symbols, 3 TUs) followed by warm replay (0 TUs re-parsed, no
crash) — the exact operation that killed children under 18.1.1.
The AST replay-walk segfaults were therefore an 18.1.1 engine bug
(a known libclang deserialization fragility class), not a defect in
the walk or the cache code. The quarantine/tombstone mitigation
implemented earlier and then cut by operator decision stays cut;
its rationale (a tombstone-less loop) is now moot for this symptom.

#### ng22 live re-validation (cold + warm)

`config-ng22.yaml` (based on `config-phase3f.yaml`, pre-provisioned
`env/src/{dcpl,pybind11,Eigen}`), store `profile_lib-ng22.db`,
logs `auto-index-ng22-{cold,warm}.log`, both runs under `ulimit -c 0`:

* Cold (`EXIT_COLD=2`): `local:dcpl` 2276 cpp symbols, 2257 LLM
  calls, 25 fresh skips, 2 deferred; `github:davidel/fast_tree`
  155 symbols (cpp 117 + python 37, plus `::PyInit_fast_tree_pylib`
  counted among cpp), 154 LLM calls, 1 fresh skip, 0 deferred,
  2 websearch calls. Compile DB generated (27 entries); dcpl parsed
  via its discovered env-tree `compile_commands.json` (80 files,
  4 session TUs); fast_tree 18 files / 3 session TUs.
* Warm (`EXIT_WARM=0`): fast_tree only — 155 symbols, 10 LLM calls,
  145 fresh skips, 0 deferred, 0 websearch calls; 18 files /
  3 session TUs parsed again, no parse-child crash. (A warm CLI
  re-parse of dcpl itself was not exercised this run; dcpl warm
  replay is covered by the subprocess probe above.)
* Store comparison vs `profile_lib-phase3f.db`: ng22 2430 symbols
  (dcpl 2276; fast_tree cpp 117 + python 37) / 1050 deps vs
  phase3f 1327 symbols (dcpl 1205; fast_tree cpp 85 + python 37) /
  518 deps. `::PyInit_fast_tree_pylib` present in ng22 (absent in
  phase3f); junk `::PYBIND11_MODULE` gone; the `TEST` macro family
  (60 in phase3f) gone (remaining `::test` matches are legitimate
  `nlohmann::detail` functions). No new core dumps.
* Caveats: cold exit 2 is dcpl's 2 deferred symbols (identity not
  yet pinned); `nlohmann::detail` summarization warnings (empty LLM
  reply at `max_tokens=16384`) are non-fatal; the warm log still
  shows `Environment installer: pip download fast_tree_pylib failed`.

#### Re-probe verdict (token-free; probe script and artifacts were scratch-local and are gone with scratch — the live-validation recipe now lives in `scripts/e2e2/README.md`)

No LLM calls: path inspection on a generated DB plus direct
`ClangSession` parses in isolated subprocesses.

* **Part 1 — dangling is live.** Fresh `generate_compile_db` on a
  fast_tree copy with the configure-env lever: 27 entries; 26 carry
  glued `-I<scratch>/.compile-db-scratch/_deps/dcpl-src/include`
  (plus googletest variants); none rewritten; the scratch dir is
  deleted afterwards, so every such path is nonexistent.
  `FETCHCONTENT_SOURCE_DIR_DCPL` was set in the env, yet CMake still
  fetched into `_deps/dcpl-src` — the env dcpl tree was not used.
  That non-redirection is confirmed still open; root cause not yet
  pinned.
* **Part 2 — parses do not degrade** (12 CPP files):

  | Mode | Symbols | Covered | PyInit | Junk |
  |---|---|---|---|---|
  | DB flags | 116 | 12/12 | `::PyInit_fast_tree_pylib` present | none |
  | Heuristic | 107 | 12/12 | absent | `PYBIND11_MODULE` present |

  DB-mode is strictly better here: the dangling dcpl include is
  masked because dcpl headers also arrive via env provisioning,
  while heuristic mode is what produced the junk macro names.
  Interpretation: the 18.1.1 engine was the dominant cause of the
  phase3e/3f symptoms; the scratch-path defect is real but
  currently benign for this repo. No new core dumps.

#### What remains open (re-scoped)

* Zero python→cpp and zero cpp→python dependency edges in **both**
  stores, and 0 deps involving `PyInit_fast_tree_pylib`, even though
  the symbol now exists. The bridge question is therefore *not*
  explained by the macro-expansion symptom and needs its own probe:
  does anything emit an edge from the Python import side to the
  extension entry point, and should the `fast_tree_pylib` installer
  attempt (phantom-fetch shape) be suppressed once the symbol
  resolves locally?
* The generated-DB scratch-path code question is *not* proven fixed:
  no code changed in `compile_db.py` between phase3f and ng22, yet
  the symptoms vanished. Re-probe under ng22 whether generated DBs
  still reference ephemeral `.compile-db-scratch/_deps/...` paths,
  whether `_rewrite_scratch_paths` still misses glued `-I<scratch>`
  prefixes, and whether session DB-flag parses still degrade
  (earlier probe under 18.1.1: 80 symbols/51 covered vs heuristic
  1959/68). Only if the re-probe shows live dangling does the
  candidate fix shape below apply.
* Secondary unexplained fact, still open:
  `FETCHCONTENT_SOURCE_DIR_DCPL` did not redirect dcpl sources to
  the env tree (`_deps/dcpl-src/src/*.cc` persisted in generated
  DBs). Masked in the ng22 run because dcpl was indexed from its
  env-tree discovered DB.
* Candidate fix shape (only if re-probe shows live dangling; to be
  designed, not yet approved): generated DBs never reference
  ephemeral scratch — rewrite glued + separated prefixes, map
  `_deps/<name>-src` → real env trees when the lever is active;
  discovered DBs with the same shape need the same treatment.

#### Original (18.1.1-era) record — superseded above

Status at the time (root-caused under the fault engine, fix
deliberately not yet designed): the blast radius is one entry-point
symbol, one junk macro symbol, a severed python↔cpp bridge, and one
phantom verdict — not worth chasing ahead of the generation-layer
design it implies.

* Symptom (phase3e/phase3f live stores, `github:davidel/fast_tree`):
  `PyInit_fast_tree_pylib` absent, `::PYBIND11_MODULE` present as a
  junk function symbol; the binding implementations
  (`fast_tree::pymod::*`) are present; zero python→cpp dependency
  edges (18 python-origin edges stay inside Python, 22 cpp-origin
  edges inside C++); phantom `EXTERNAL_UNRESOLVABLE`
  `python:fast_tree_pylib` verdict (the package's own extension
  module treated as an external to fetch). `TEST` ×6 macro-name
  symbols are the same family.
* Root cause (generation layer, NOT the walk): generated compile-DB
  entries reference the ephemeral build scratch —
  `-I…/.compile-db-scratch/_deps/dcpl-src/include` (glued form) and
  separated `-isystem <scratch>/…` — which `generate_compile_db`
  deletes after configure. `_rewrite_scratch_paths` rewrites the
  separated form to `<root>/_deps/…` (still nonexistent) and does
  not rewrite glued `-I<scratch>/…` at all. Session DB-flag parses
  therefore degrade near-empty (probe: dcpl DB-mode 80 symbols /
  51 covered vs heuristic 1959 / 68); the per-file rescue does the
  real work with heuristic flags, under which `Python.h` is
  unresolved, preprocessing of pybind11 headers aborts early, the
  `PYBIND11_MODULE` macro definition never becomes available, and
  the invocation is recorded by its macro token. Under faithful
  flags (resolvable `Python.h`) libclang expands the paste macro
  correctly — the walk is innocent.
* Secondary unexplained fact: `FETCHCONTENT_SOURCE_DIR_DCPL` did
  not redirect dcpl sources to the env tree in generated entries
  (`_deps/dcpl-src/src/*.cc` persisted). Reason not yet pinned.
* Candidate fix shape (to be designed, not yet approved): generated
  DB entries must never reference ephemeral build-scratch paths —
  rewrite glued and separated scratch prefixes generically, and map
  `_deps/<name>-src` prefixes to the real env trees when the
  configure-env lever is active (the lever already knows the
  mapping). A discovered (not generated) DB with the same dangling
  shape needs the same treatment (the dcpl env-tree
  `compile_commands.json` exhibits it).
* Related, same park-it decision — AST replay-walk segfault: some
  cached session ASTs (11 of 114 sampled) load cleanly but segfault
  `clang_visitChildren` on replay-walk, deterministically, content-
  dependent (large TUs; dcpl's 11 MB batch crashes across three
  independently written generations). The cache writer is atomic
  and sound; this is libclang deserialization fragility, not
  corruption. Pre-existing at HEAD (baseline code crashes
  identically): a warm replay kills the parse child and fails that
  package's indexing. A quarantine-and-retry mitigation was
  implemented, live-proven (phase3e self-healed), then **cut by
  operator decision**: without a tombstone for crash-prone plans it
  loops forever (crash → cold retry → re-store crasher → crash
  next warm run). Proper fix candidates, unscoped: root-cause the
  crashing cursor kinds under gdb, or tombstone quarantined plans
  so they are never replayed/re-stored. The AST cache key also does
  not version extractor changes (clang version + plan + flags
  only), so warm replay can retain pre-fix baked-in spellings —
  candidate: a walk-schema component in the cache key.

---

## Next steps

Done: items 1–2, step 1b, Part B phases 1–2, the web finder (B.5
stage 3), the configure-env lever, and the fidelity fixes — all
committed (see Status). Step 1b's record,
kept for reference: `_session_parse` / hard-fail guard key off adapter
attributes `REQUIRES_SESSION_PARSE` (default False) and
`SESSION_BACKEND`; session-result import grouping goes through the
`session_import_groups` adapter hook (registration rejects a
session-backed adapter that does not override it; `rescue_fn` is
injected unconditionally); gate spelling_roots / declared attribution
key off the `DECLARED_FILE_ATTRIBUTION` capability flag (a backend
property, not a language property; `declared_edges` /
`attributed_calls` in `run_state.py` and the stats dict);
`query/fetcher._interpretation` dispatches per symbol via the adapter
`interpretation` hook. Identity-shaped checks stay explicit:
`classify_cpp`, gate bracket-include handling, stats-key *values*,
`LANGUAGE_TAGS`.

Open, in suggested order:

1. **Python↔cpp bridge probe**: with `::PyInit_fast_tree_pylib` now
   indexed, find why there are still zero cross-language edges and
   0 deps involving it, and whether the
   `pip download fast_tree_pylib failed` installer attempt should be
   suppressed once the symbol resolves locally.
2. **Pin the 2 deferred dcpl symbols** behind cold exit 2 (identity
   not yet recorded) and confirm whether they are the known
   `mlmisc/dataset_base.py`-style cycle shape or something new.
3. **Warm CLI re-parse of dcpl** to close the replay coverage gap
   (fast_tree warm replay is live-confirmed; dcpl warm replay is
   probe-confirmed only). Include the still-unexplained
   `FETCHCONTENT_SOURCE_DIR_DCPL` non-redirection check while
   there.
4. **Choose the fork**: design C.2's generation-layer fix as
   optional hardening (its own design note + review before code —
   the re-probe shows live dangling but no parse degradation for
   fast_tree); the CMake build method is implemented (separate
   `build_policy` opt-in); vcpkg/conan build methods remain a
   separate opt-in; or use the current index as-is for Q&A.
