# MORE_FIXES — Multi-language packages, then environment installs

Status: open items only. Parts A and 1b, C.1, Part B phases 1–2, the
configure-env lever, the fidelity fixes, and the CMake build method are
implemented and committed (see git history); their records have been
removed from this document. What remains is the environment-install
design record (Part B, kept as the reference
for the remaining vcpkg/conan build methods), the re-scoped C.2 concern, and the next
steps below.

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
   participates, header dirs under `apt-root`/`rpm-root`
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

### B.8 Remaining

Implemented (removed from this record): B.1–B.4.1 + B.5 stages 1–2, B.4.2
header env, B.5 stage 3 (websearch+LLM naming oracle, gated by
`install_policy: auto` only), and the CMake build method (git clone →
templated cmake configure/build into `cmake/<name>`, separate
`build_policy` opt-in). **Remaining:** vcpkg/conan build methods,
evidence-gated — take up only with a design note if a real tree needs
them.

---

## Part C — Small fixes (independent, any time)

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

## Next steps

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
