"""CLI entrypoint: `python -m ai_librarian.cli index <target>`.

The CLI is the thin orchestration layer. It does not implement indexing,
search, or fetching itself — it wires together services from
`ai_librarian.service` and hands them to the pipeline or query engine.

Subcommands (Phase 3 scope; query commands land with Phase 4):

* ``index`` — acquire + index one package (local path or git URL).
* ``auto-index`` — recursive DAG indexing: unresolved EXTERNAL
  dependencies of already-indexed packages become new targets, located
  via configured source roots, until a fixpoint (or the
  ``auto_index_max_packages`` cap stops the run, reporting the
  remaining count).
* ``search`` — hybrid recall (FTS5 lexical + vec0 vector) with optional
  LLM query rewrite and LLM rerank; agent-lean dict output.
* ``fetch-source`` — resolve a symbol_id to source text, a URL, or
  unavailable; optionally attach depth-1 internal deps.
* ``mcp`` — serve the MCP server, stdio or HTTP (AI coding agent bridge).

Exit semantics (the failure policy): individual package failures are
logged + tallied, the run continues; a non-empty tally exits 1.
``MissingDependenciesError`` without ``--auto-index`` is also a
tallied failure (the operator must extend the registry, index the
provider first, or enable recursion). A run that completes but left
deferred symbols (summarize/embedding failures that kept structural
records; see the indexer's deferred ledger) exits 2 — re-run the
same command to repair them. A hard failure beats the deferral exit.

Data flow through `main()`:

  1. Parse CLI args (argparse).
  2. Load config: CLI overrides > env (AI_LIBRARIAN_*) > YAML file >
     built-in defaults (see config.load_config).
  3. Open services once per run: IndexStore (SQLite KV/FTS/vec),
     LLMGateway (rate-limited, model-stack rotation), optional
     websearch backends (shared transport, one rate-limit pool).
  4. Dispatch to the subcommand handler; every handler receives the
     same `config`, `store`, and `gateway` instances so rate-limit
     state and connection pools are shared across packages.
  5. On `index`/`auto-index`: for each target, `_index_one` runs the
     full pipeline (source load -> parse -> import gate -> summarize ->
     persist). Deferred symbols do not fail the run; they exit 2 so
     the operator can re-run.
  6. Close the store.

All exit codes flow through `tally.exit_code()` so a single hard
failure wins over any number of deferrals.
"""

import argparse
import concurrent.futures
import json
import logging
import os
import sys

import yaml

from ai_librarian import service
from ai_librarian.config.defaults import QUERY_SEARCH_LIMIT
from ai_librarian.config.loader import load_config
from ai_librarian.config.overrides import overrides_from_specs
from ai_librarian.indexer.errors import MissingDependenciesError, SourceLoadError
from ai_librarian.indexer.import_gate import (
    IMPORT_EXTERNAL,
    IMPORT_EXTERNAL_UNRESOLVABLE,
)
from ai_librarian.indexer.install_spec import generate_install_spec
from ai_librarian.indexer.lanes import verdict_root
from ai_librarian.indexer.pipeline import IndexPipeline
from ai_librarian.indexer.resume import completed_version
from ai_librarian.indexer.source_loader import loaded_source
from ai_librarian.logging_setup import FailureTally, setup_logging
from ai_librarian.models import LANGUAGE_TAGS
from ai_librarian.parsing.cpp.clang_session import ClangSession
from ai_librarian.parsing.pool import ParseWorkerPool
from ai_librarian.shutdown import EXIT_INTERRUPTED
from ai_librarian.shutdown import GUARD as _shutdown_guard
from ai_librarian.storage.base import (
    UnsupportedCapabilityError,
    parse_index_store_uri,
)

_LOG = logging.getLogger("ai_librarian.cli")

# Component construction lives in `ai_librarian.service` so the MCP
# server and query subcommands share one wiring. The CLI calls
# service.open_store / service.open_gateway directly; there are no
# module-level aliases — tests monkeypatch service.open_store /
# service.open_gateway instead.


def _websearch_tools(config):
  """(config, searcher, fetch) for one CLI run, or all-None under "never".

  Built once per run and shared across every package the command
  touches; transport reuse matters when the backend chain has rate
  limits.
  """
  if config.websearch.policy == "never":
    return None, None, None
  searcher, fetch = service.websearch_services(config)
  return config.websearch, searcher, fetch


def _replace_install_spec(package, install_spec):
  """PackageRecord with the generated InstallSpec attached."""
  return package.replace(install_spec=install_spec)


def _index_one(target,
               config,
               store,
               tally,
               websearch_config=None,
               web_searcher=None,
               fetch_url_fn=None,
               gateway=None,
               clang_session=None,
               parse_pool=None,
               defer_missing=False,
               collect=None):
  """Acquire, install-spec, pipeline-index one target; returns package.

  Stage-by-stage data flow for one target:

    1. load_source() -> LoadedSource
       - Git clone (remote URL) or filesystem scan (local path)
       - Produces: package metadata, source file list, manifests,
         workspace root path

    2. generate_install_spec() -> InstallSpec
       - LLM reads manifests (pyproject.toml, setup.py, CMakeLists.txt,
         package.json, etc.) and emits build/install instructions
       - Requires gateway (LLM call); failures are tallied, not fatal

    3. IndexPipeline.run() -> full parse/summarize/persist cycle
       - ParseWorkerPool: libclang workers boot once, reused across
         all files in the package (boot cost ~1s amortized)
       - Per file: adapter parse -> ExtractedSymbol + ModuleImports
       - ImportGate classifies each import root:
           INTERNAL   -> same package, record dependency edge
           KNOWN      -> ecosystem registry/stdlib/language header,
                           record edge, no indexing, no websearch
           EXTERNAL   -> unresolved dep; queued for discovery (auto-index)
                         or tallied as missing (plain `index`)
       - Per symbol: LLM summarize (gateway, rate-limited,
         model-stack rotation) -> ExtractedSymbol.summary
       - Persist: KV + FTS5 + vec0 rows in one SQLite transaction so
         no symbol is half-searchable if the process dies mid-write

    4. Deferred ledger: symbols whose summarize/embedding fail keep
       their structural record (name, signature, call edges) and are
       marked deferred. Run exits 2; operator re-runs to repair.

  ``gateway``, the ``websearch_*`` triple, ``clang_session`` and the
  shared parse worker pool are run-level services built once by the
  caller (``main``/_run_auto_index) and passed down; when omitted,
  they are constructed here so direct callers (tests) keep working.
  Rebuilding them per package would re-probe the embedding dimension,
  reset the rate limiter, drop connection pools — and re-parse the
  libclang toolchain probe.

  Failure policy: every failure is logged + tallied, never raised.
  ``defer_missing`` (auto-index's discovery passes) logs a
  missing-dependencies result without tallying it — the retry pass
  decides the final outcome, and only *that* outcome counts.
  """
  _LOG.info("Indexing %s", target)
  try:
    with loaded_source(target,
                       source_roots=_effective_lookup_paths(config),
                       git_clone_hosts=config.git_clone_hosts,
                       git_allow_file_targets=config.git_allow_file_targets,
                       store=store) as loaded:
      package, pipeline = _build_pipeline(config,
                                          store,
                                          loaded,
                                          gateway=gateway,
                                          websearch_config=websearch_config,
                                          web_searcher=web_searcher,
                                          fetch_url_fn=fetch_url_fn,
                                          clang_session=clang_session,
                                          parse_pool=parse_pool,
                                          collect=collect)
      stats = pipeline.run()
    # compile-db → heuristic degradations: warned at point of occurrence
    # by the pipeline; here they are
    # re-surfaced on the run summary, and — with
    # `indexer.compile_db_fallback_fatal` — escalated into a tally
    # failure (exit code 1) for deployments that must never index with
    # guessed flags.
    for reason, detail in stats.get("compile_db_fallbacks") or ():
      _LOG.warning("Compile-db fallback[%s] %s: %s", reason, package.package_id, detail)
      if config.indexer.compile_db_fallback_fatal:
        tally.record("compile-db-fallback", f"{package.package_id}: "
                     f"{reason}: {detail}")
    _LOG.info("Indexed %s: %s symbols, %s llm calls, %s websearch calls",
              package.package_id, stats.get("symbols",
                                            "?"), stats.get("llm_calls", "?"),
              stats.get("websearch_calls", 0))
    return package
  except SourceLoadError as error:
    tally.record("source-load", f"{target}: {error}")
    return None
  except MissingDependenciesError as error:
    if not defer_missing:
      tally.record("missing-dependencies", str(error))
    else:
      _LOG.info("Deferring %s: %s", target, error)
    return None
  except Exception as error:  # failure policy: tally, keep going
    tally.record("indexing", f"{target}: {error}")
    return None


def _build_pipeline(config,
                    store,
                    loaded,
                    gateway=None,
                    websearch_config=None,
                    web_searcher=None,
                    fetch_url_fn=None,
                    clang_session=None,
                    parse_pool=None,
                    collect=None):
  """Build the IndexPipeline for an already-acquired source.

  ``loaded`` is the ``LoadedSource`` from the caller's
  ``loaded_source(...)`` block; this function only *reads* it — the
  caller's context manager owns acquisition and cleanup, so a failure
  here neither leaks nor discards the workspace early.

  Returns ``(package, pipeline)``.
  """
  package = loaded.package
  if collect is not None:
    # Hand the scanned manifests to the caller (auto-index's env
    # discovery reads declared dependencies from them); the default
    # None keeps every other caller byte-identical.
    collect["manifests"] = loaded.manifests
    collect["workspace_path"] = loaded.workspace_path
  install_spec = generate_install_spec(gateway or service.open_gateway(config),
                                       package,
                                       loaded.manifests,
                                       workspace_root=loaded.workspace_path)
  package = _replace_install_spec(package, install_spec)
  # Websearch lane (6.6): the caller's shared toolset is used when
  # injected; only direct callers (tests) fall back to building one
  # here — never per package, or backend rate limits re-prime.
  if websearch_config is None and config.websearch.policy != "never":
    websearch_config = config.websearch
    web_searcher, fetch_url_fn = service.websearch_services(config)
  pipeline = IndexPipeline(store,
                           gateway or service.open_gateway(config),
                           package,
                           loaded.workspace_path,
                           source_lookup_paths=_effective_lookup_paths(config),
                           websearch_config=websearch_config,
                           web_searcher=web_searcher,
                           fetch_url_fn=fetch_url_fn,
                           clang_session=clang_session or ClangSession(),
                           max_summary_chars=config.max_summary_chars,
                           max_context_lines=config.max_context_lines,
                           max_workers=config.indexer.max_workers,
                           deferred_retry_rounds=config.indexer.deferred_retry_rounds,
                           parse_idle_timeout_s=config.indexer.parse_idle_timeout_s,
                           compile_commands=config.indexer.compile_commands,
                           compile_db_timeout_s=config.indexer.compile_db_timeout_s,
                           compile_db_max_groups=config.indexer.compile_db_max_groups,
                           parse_pool=parse_pool,
                           env_include_dirs=_env_include_dirs(config),
                           env_cmake_env=_env_cmake_env(config, loaded.manifests),
                           manifests=loaded.manifests)
  return package, pipeline


def _effective_lookup_paths(config):
  """Configured lookup roots plus the env `src/` dir when enabled.

  The environment folder joins the lookup ladder in-memory only (the
  config object is never mutated): providers cloned/installed under
  ``<root>/src/<name>`` are then found by the existing source-loader
  and auto-index discovery machinery, and classify INTERNAL once
  indexed. Disabled env (empty root) leaves the ladder untouched.
  """
  paths = list(config.source_lookup_paths or ())
  root = getattr(config, "environment_root", "") or ""
  if root:
    src = os.path.join(root, "src")
    if src not in paths:
      paths.append(src)
  return paths


def _cmake_stub_prefix(config):
  """Dir holding generated stub `<name>Config.cmake` files.

  Sibling of the index-store DB (``<db dir>/cmake-stub-prefix``):
  derivable state with the store's lifecycle, outside both the
  workspace and the operator's env root. Returns ``""`` when the
  store URI is not a sqlite path (the stub lever then stays off).
  """
  uri = getattr(config, "index_store_uri", "") or ""
  try:
    scheme, path = parse_index_store_uri(uri)
  except UnsupportedCapabilityError:
    return ""
  if scheme != "sqlite" or not path:
    return ""
  path = os.path.expanduser(path)
  # Absolute: the configure subprocess runs with cwd=<workspace>, so a
  # relative prefix would silently miss (probe-caught live).
  return os.path.abspath(os.path.join(os.path.dirname(path), "cmake-stub-prefix"))


def _env_cmake_env(config, manifests):
  """CMake configure env from the env root (configure-env lever).

  ``FETCHCONTENT_SOURCE_DIR_<NAME>`` for declared repositories with a
  provisioned checkout, plus a stub-config prefix for `find_package`
  consumers (see `parsing.cmake_env`). Computed per package run, like
  ``_env_include_dirs``, so providers acquired mid-run already count.
  Empty mapping = generation stays env-neutral.
  """
  root = getattr(config, "environment_root", "") or ""
  if not root:
    return {}
  from ai_librarian.indexer.env_discovery import declared_repositories
  from ai_librarian.parsing.cpp.cmake_env import compute_cmake_env
  try:
    return compute_cmake_env(root,
                             declared_repositories(manifests),
                             stub_prefix=_cmake_stub_prefix(config) or None)
  except OSError as error:
    _LOG.warning("CMake configure env unavailable for %s: %s", root, error)
    return {}


def _env_include_dirs(config):
  """Environment header dirs for the parse session (layer B.4.2).

  Mirrors ``_effective_lookup_paths``: the header dirs of every
  provider already provisioned under the configured env root (see
  ``env_install.env_include_dirs``), so ``--env-root`` overrides work
  and an unset root feeds nothing. Computed per package run, so
  providers acquired mid-run are picked up by the next package.
  """
  root = getattr(config, "environment_root", "") or ""
  if not root:
    return ()
  from ai_librarian.indexer.env_install import env_include_dirs

  return env_include_dirs(root)


def _acquire_env_providers(config, store, package_id, manifests, web_finder_fn=None):
  """Install env providers for one consumer's unresolvable externals.

  Runs only when an environment root is configured and the policy
  allows installs ("manual" = operator-named only, "auto" =
  deterministic discovery plus the web finder when configured).
  Returns installed entries. Any failure degrades to [] —
  acquisition never aborts the run.
  """
  root = getattr(config, "environment_root", "") or ""
  policy = getattr(config, "environment_policy", "never")
  if not root or policy == "never":
    return []
  try:
    from ai_librarian.indexer.env_discovery import acquire_unresolvable
    from ai_librarian.indexer.env_install import EnvInstaller

    verdicts = store.get("symbol", store.imports_key(package_id)) or {}
    installer = EnvInstaller(root,
                             policy,
                             build_policy=getattr(config, "environment_build_policy",
                                                  "never"))
    return acquire_unresolvable(
        verdicts,
        manifests or (),
        installer,
        policy,
        operator_providers=getattr(config, "environment_providers", ()) or (),
        web_finder_fn=web_finder_fn if policy == "auto" else None,
        build_policy=getattr(config, "environment_build_policy", "never"))
  except Exception as error:  # acquisition must never abort a run
    _LOG.warning("Environment acquisition for %s failed (continuing): %s", package_id,
                 error)
    return []


def _resolve_cli_target(candidate, config):
  """Map a dependency name to an indexable target.

  Source roots are searched for a directory named after the candidate;
  URL-shaped targets pass through unchanged. None = unlocatable.
  """
  if "://" in candidate or candidate.startswith("git@"):
    return candidate
  for root in _effective_lookup_paths(config):
    probe = os.path.join(os.path.expanduser(root), candidate)
    if os.path.isdir(probe):
      return probe
  return None


def _package_id_for(target, config):
  """The package id a target resolves to (source_loader's formula).

  Used on the failure path, where no PackageRecord was returned; the
  CLI needs the id to read the persisted verdicts of the failed run.
  Mirrors `source_loader`'s identity rules: local targets anchored
  under a configured root give ``local:<relative>``, URLs keep their
  normalized form.
  """
  from ai_librarian.indexer.source_loader import parse_remote_target
  if parse_remote_target(target) is not None:
    remote = parse_remote_target(target)
    return f"{remote['kind']}:{remote['identity_path']}"
  for root in _effective_lookup_paths(config):
    root_real = os.path.realpath(os.path.expanduser(root))
    target_real = os.path.realpath(os.path.expanduser(target))
    candidate = os.path.relpath(target_real, root_real)
    if not candidate.startswith("..") and not os.path.isabs(candidate):
      return f"local:{candidate.replace(os.sep, '/')}"
  return None


def _discover_externals(config, store, package_id):
  """EXTERNAL import roots of an indexed package, name-mapped.

  The pipeline persisted each package's import verdicts (per raw
  import string) alongside its package record; the CLI reads them
  back and maps EXTERNAL names to indexable targets in the source
  roots. Unresolvable names are reported, not guessed.

  Verdicts are a snapshot from index time, so
  EXTERNAL_UNRESOLVABLE roots are re-resolved against the *current*
  ladder as well: a provider may have landed since (env acquisition
  cloning into the environment folder is the motivating case). Only
  roots that resolve now are queued; still-absent unresolvable roots
  stay silent here (the gate lane already reported them at index
  time), while missing EXTERNAL roots keep today's log line.
  """
  verdicts = store.get("symbol", store.imports_key(package_id)) or {}
  candidates = []
  for raw, verdict in sorted(verdicts.items()):
    # Stored verdicts are [verdict, target] lists; the first element
    # is the classification, the second the unresolved target.
    if verdict[0] not in (IMPORT_EXTERNAL, IMPORT_EXTERNAL_UNRESOLVABLE):
      continue
    # Exported verdict keys carry their language tag; the provider
    # name is the adapter-computed root token (``cpp:dcpl/x.h`` ->
    # ``dcpl``) — lanes owns the conversion.
    _language, name = verdict_root(raw)
    if not name:
      continue
    target = _resolve_cli_target(name, config)
    if target is None:
      if verdict[0] == IMPORT_EXTERNAL:
        _LOG.info("No source root contains %r; skipped", name)
      continue
    candidates.append((name, target))
  return candidates


def _run_auto_index(args,
                    config,
                    store,
                    tally,
                    websearch_config=None,
                    web_searcher=None,
                    fetch_url_fn=None,
                    gateway=None,
                    clang_session=None):
  """Recursive DAG indexing up to the MAX_PACKAGES cap.

  Two-phase rounds: a round indexes every queued target, tolerating
  missing-dependency failures (deferred); then each round discovers
  new EXTERNAL names, maps them to source-root targets, and queues
  another round so providers land before their consumers re-try.
  The visited set deduplicates; the cap bounds total indexings.

  There is no re-check of `is_completed` markers here: freshness for a
  *completed* package is a package-level decision (dep-tree hash in the
  pipeline's run path), so auto-index only (re)visits packages that
  failed or were discovered during this run. The markers remain the
  freshness API (`set_completed` in the pipeline's completion path,
  `is_completed` available to future resume tooling).
  """
  queue = list(args.targets)
  deferred = set()
  visited = set()
  indexed_ids = set()
  cap = max(1, config.auto_index_max_packages)
  web_finder_fn = None
  if (getattr(config, "environment_policy", "never") == "auto" and
      gateway is not None and web_searcher is not None):
    from ai_librarian.indexer.env_discovery import make_web_finder

    web_finder_fn = make_web_finder(gateway, web_searcher, fetch_url_fn)
  pool_size = int(config.indexer.parse_pool_size)
  # The pool is ALWAYS on: even at size 1 it amortizes the spawned
  # child's interpreter + libclang boot across packages AND across
  # per-file rescues, which is what keeps warm runs fast (a one-shot
  # spawn per rescue re-pays ~1s of boot every
  # time — measured as a 3.2x warm regression on fmt before this).
  pool = ParseWorkerPool(size=pool_size,
                         idle_timeout_s=config.indexer.parse_idle_timeout_s)
  try:
    if pool_size > 1:
      # Wave mode: each round's whole queue is indexed concurrently,
      # one pipeline thread per target, leasing the shared pool.
      # Discovery still happens after the wave joins — the store is
      # only touched sequentially. A wave is mutually independent with
      # one documented exception: a consumer named on the initial
      # command line alongside its provider defers to the retry pass
      # (same end state, one extra round).
      while queue:
        if _shutdown_guard.stop_requested:
          _LOG.warning("Shutdown: %d queued target(s) left for the next run",
                       len(queue))
          break
        if len(indexed_ids) >= cap:
          _LOG.warning(
              "auto-index reached auto_index_max_packages=%s; %d target(s) "
              "remain: %s", cap, len(queue), queue)
          tally.record("auto-index-capped", f"{len(queue)} remaining: {queue}")
          break
        wave = list(dict.fromkeys(t for t in queue if t not in visited))
        queue = []
        if not wave:
          break
        keep = max(0, cap - len(indexed_ids))
        overflow = wave[keep:]
        wave = wave[:keep]
        if overflow:
          _LOG.warning(
              "auto-index reached auto_index_max_packages=%s; %d target(s) "
              "remain: %s", cap, len(overflow), overflow)
          tally.record("auto-index-capped", f"{len(overflow)} remaining: {overflow}")
        if not wave:
          break
        visited.update(wave)
        _run_wave(wave,
                  config,
                  store,
                  tally,
                  websearch_config,
                  web_searcher,
                  fetch_url_fn,
                  gateway=gateway,
                  clang_session=clang_session,
                  pool=pool,
                  size=pool_size,
                  indexed_ids=indexed_ids,
                  deferred=deferred,
                  queue=queue,
                  visited=visited)
    else:
      # Sequential rounds (default): byte-for-byte the pre-pool
      # behavior, discovery interleaved between single targets; the
      # pool only amortizes child boot behind the scenes.
      while queue:
        if _shutdown_guard.stop_requested:
          _LOG.warning("Shutdown: %d queued target(s) left for the next run",
                       len(queue))
          break
        if len(indexed_ids) >= cap:
          _LOG.warning(
              "auto-index reached auto_index_max_packages=%s; %d target(s) "
              "remain: %s", cap, len(queue), queue)
          tally.record("auto-index-capped", f"{len(queue)} remaining: {queue}")
          break
        target = queue.pop(0)
        if target in visited:
          continue
        visited.add(target)
        _index_and_discover(target,
                            config,
                            store,
                            tally,
                            websearch_config,
                            web_searcher,
                            fetch_url_fn,
                            gateway=gateway,
                            clang_session=clang_session,
                            pool=pool,
                            web_finder_fn=web_finder_fn,
                            indexed_ids=indexed_ids,
                            deferred=deferred,
                            queue=queue,
                            visited=visited)
    _retry_deferred(deferred,
                    config,
                    store,
                    tally,
                    websearch_config,
                    web_searcher,
                    fetch_url_fn,
                    gateway,
                    clang_session,
                    pool=pool,
                    indexed_ids=indexed_ids)
  finally:
    pool.close()
  return indexed_ids


def _already_indexed(store, target, config):
  """Completed version for `target`, or None when it needs (re)indexing.

  Two conditions must hold for a skip: the completion marker
  BookkeepingStage writes last exists for the record's version (an
  interrupted run leaves no marker), and the package's deferred
  ledger is empty (a run that exited 2 with deferred symbols must be
  re-run to repair, never skipped).
  """
  package_id = _package_id_for(target, config)
  if not package_id:
    return None
  version = completed_version(store, package_id)
  if version is None:
    return None
  ledger = store.get("symbol", store.deferred_key(package_id)) or {}
  if ledger:
    return None
  return version


def _index_and_discover(target,
                        config,
                        store,
                        tally,
                        websearch_config,
                        web_searcher,
                        fetch_url_fn,
                        gateway=None,
                        clang_session=None,
                        pool=None,
                        web_finder_fn=None,
                        indexed_ids=None,
                        deferred=None,
                        queue=None,
                        visited=None):
  """Sequential round: index one target, then discover its providers.

  A deferred (package-less) target still reveals its externals: the
  pipeline persisted the failed run's import verdicts, so providers
  are discovered now and land before the retry pass. Mutates the
  run-state sets (``indexed_ids``, ``deferred``, ``queue``) in place.

  A target whose completion marker exists is skipped: its external
  roots are still re-discovered (cheap, read-only) so downstream
  discovery stays identical to a fresh run.
  """
  done = _already_indexed(store, target, config)
  if done is not None:
    _LOG.info("Skipping %s: already indexed (version %s)", target, done)
    package_id = _package_id_for(target, config)
    for _raw, dep_target in _discover_externals(config, store, package_id):
      if dep_target not in visited:
        queue.append(dep_target)
    return
  collected = {}
  package = _index_one(target,
                       config,
                       store,
                       tally,
                       websearch_config,
                       web_searcher,
                       fetch_url_fn,
                       gateway=gateway,
                       clang_session=clang_session,
                       parse_pool=pool,
                       defer_missing=True,
                       collect=collected)
  if package is None:
    package_id = _package_id_for(target, config)
    _acquire_env_providers(config,
                           store,
                           package_id,
                           collected.get("manifests"),
                           web_finder_fn=web_finder_fn)
    for _raw, dep_target in _discover_externals(config, store, package_id):
      if dep_target not in visited:
        queue.append(dep_target)
    deferred.add(target)
    return
  indexed_ids.add(package.package_id)
  _acquire_env_providers(config,
                         store,
                         package.package_id,
                         collected.get("manifests"),
                         web_finder_fn=web_finder_fn)
  for _raw, dep_target in _discover_externals(config, store, package.package_id):
    if dep_target not in visited:
      queue.append(dep_target)


def _retry_deferred(deferred,
                    config,
                    store,
                    tally,
                    websearch_config,
                    web_searcher,
                    fetch_url_fn,
                    gateway,
                    clang_session,
                    pool=None,
                    indexed_ids=None):
  """Retry pass: providers may now make deferred consumers indexable.

  Here a *final* missing-dependencies failure tallies for real. The
  retry is allowed even at the cap: it never indexes a *new* package,
  it completes one this run already attempted.
  """
  for target in sorted(deferred):
    if _shutdown_guard.stop_requested:
      _LOG.warning("Shutdown: %d deferred target(s) left for the next run",
                   len(deferred))
      break
    package = _index_one(target,
                         config,
                         store,
                         tally,
                         websearch_config,
                         web_searcher,
                         fetch_url_fn,
                         gateway,
                         clang_session,
                         parse_pool=pool)
    if package is not None:
      indexed_ids.add(package.package_id)


def _run_wave(wave,
              config,
              store,
              tally,
              websearch_config,
              web_searcher,
              fetch_url_fn,
              gateway=None,
              clang_session=None,
              pool=None,
              size=2,
              indexed_ids=None,
              deferred=None,
              queue=None,
              visited=None):
  """Index one wave concurrently; post-process bookkeeping in wave order.

  Every target runs ``_index_one`` on its own thread (the pipeline is
  I/O-bound: LLM summarize calls and websearch), sharing the one parse
  worker pool for libclang children. Results are collected after the
  wave joins, in wave order, so the deferral dance and the discovery
  queue stay deterministic regardless of thread completion order.
  """
  web_finder_fn = None
  if (getattr(config, "environment_policy", "never") == "auto" and
      gateway is not None and web_searcher is not None):
    from ai_librarian.indexer.env_discovery import make_web_finder

    web_finder_fn = make_web_finder(gateway, web_searcher, fetch_url_fn)
  wave_results = {}
  collected_by_target = {}
  # A wave is atomic by design: the stop flag is checked between
  # waves (in _run_auto_index), never mid-wave, so bookkeeping stays
  # in wave order and a half-scheduled wave can't outlive the flag.
  with concurrent.futures.ThreadPoolExecutor(max_workers=size) as executor:
    futures = {}
    for target in wave:
      collected = {}
      collected_by_target[target] = collected
      futures[target] = executor.submit(_index_one,
                                        target,
                                        config,
                                        store,
                                        tally,
                                        websearch_config,
                                        web_searcher,
                                        fetch_url_fn,
                                        gateway=gateway,
                                        clang_session=clang_session,
                                        parse_pool=pool,
                                        defer_missing=True,
                                        collect=collected)
    for target, future in futures.items():
      try:
        wave_results[target] = future.result()
      except Exception as error:  # noqa: BLE001 — failure policy: tally
        tally.record("indexing", f"{target}: {error}")
        wave_results[target] = None
  for target in wave:
    package = wave_results[target]
    manifests = (collected_by_target.get(target) or {}).get("manifests")
    if package is None:
      # A deferred target still reveals its externals (see the
      # sequential branch).
      package_id = _package_id_for(target, config)
      _acquire_env_providers(config,
                             store,
                             package_id,
                             manifests,
                             web_finder_fn=web_finder_fn)
      for _raw, dep_target in _discover_externals(config, store, package_id):
        if dep_target not in visited:
          queue.append(dep_target)
      deferred.add(target)
      continue
    indexed_ids.add(package.package_id)
    _acquire_env_providers(config,
                           store,
                           package.package_id,
                           manifests,
                           web_finder_fn=web_finder_fn)
    for _raw, dep_target in _discover_externals(config, store, package.package_id):
      if dep_target not in visited:
        queue.append(dep_target)


_OUTPUT_SUFFIXES = {
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".txt": "text",
}


def _output_format(value):
  """argparse type: validate --output by extension before any real work.

  Returns ``(path, format)``; the format is detected from the path's
  extension (``.json``, ``.yaml``/``.yml``, ``.txt``).
  """
  suffix = os.path.splitext(value)[1].lower()
  fmt = _OUTPUT_SUFFIXES.get(suffix)
  if fmt is None:
    raise argparse.ArgumentTypeError(
        f"--output {value!r}: supported extensions are .json, .yaml, .yml, .txt")
  return (value, fmt)


class _LiteralStr(str):
  """A string rendered as a YAML literal block (values only, never keys)."""


class _OutputDumper(yaml.SafeDumper):
  pass


_OutputDumper.add_representer(
    _LiteralStr, lambda dumper, data: dumper.represent_scalar(
        "tag:yaml.org,2002:str", data, style="|"))


def _mark_literal(data):
  """Wrap multiline string values so YAML renders them as literal blocks."""
  if isinstance(data, str):
    return _LiteralStr(data) if "\n" in data else data
  if isinstance(data, list):
    return [_mark_literal(item) for item in data]
  if isinstance(data, dict):
    return {key: _mark_literal(value) for key, value in data.items()}
  return data


def _dump_structured(data, fmt):
  """Render structured query data as JSON or YAML text."""
  if fmt == "json":
    return json.dumps(data, indent=2) + "\n"
  return yaml.dump(_mark_literal(data),
                   Dumper=_OutputDumper,
                   default_flow_style=False,
                   sort_keys=False,
                   allow_unicode=True)


def _render_search_text(results):
  """The human-readable search listing, as a string."""
  if not results:
    return "No matches\n"
  lines = []
  width = max(len(r["symbol_id"] or "") for r in results)
  for result in results:
    summary = (result.get("summary") or "").splitlines()[0][:60]
    lines.append(f"{result['symbol_id']:<{width}}  "
                 f"{result.get('package_name') or '-':<12}  {summary}")
  return "\n".join(lines) + "\n"


def _render_fetch_text(result):
  """The human-readable fetch listing, as a string."""
  coords = result.get("coordinates") or {}
  lines = [
      f"symbol_id:      {result['symbol_id']}",
      f"qualified_name: {result['qualified_name']}",
      f"kind:           {result['kind']}",
      f"package:        {result.get('package_name') or '-'} "
      f"({result['package_id']})",
  ]
  if result.get("signature"):
    lines.append(f"signature:      {result['signature']}")
  if coords:
    lines.append(f"location:       {coords.get('relative_path')}:"
                 f"{coords.get('start_line')}-{coords.get('end_line')}")
  if result.get("source_location") == "index":
    lines.append("--- source (index) ---")
  else:
    lines.append("source:         unavailable")
  if result.get("source_text"):
    text = result["source_text"]
    lines.append(text if text.endswith("\n") else text + "\n")
  for dep in result.get("internal_deps", ()):
    dep_loc = dep.get("source_location")
    lines.append(f"dep:            {dep['symbol_id']} "
                 f"[{dep.get('package_name') or '-'}] ({dep_loc})")
  return "\n".join(lines) + "\n"


def _render_output(data, human_text, known):
  """Write the --output file if given, else print the human listing.

  Structured payloads are fully rendered before the file is opened,
  so a failed render never creates or truncates the output file.
  """
  if known.output_format is None:
    sys.stdout.write(human_text)
    return
  path, fmt = known.output_format
  text = human_text if fmt == "text" else _dump_structured(data, fmt)
  with open(path, "w", encoding="utf-8") as handle:
    handle.write(text)


def _emit_search_results(results, known):
  _render_output(results, _render_search_text(results), known)


def _emit_fetch_result(result, known):
  _render_output(result, _render_fetch_text(result), known)


def _count_deferred(store, package_ids):
  """Total deferred symbols across packages (0 when none).

  Reads each package's deferred side record; members are stored per
  entry so callers can name them without re-parsing.
  """
  total = 0
  for package_id in package_ids:
    record = store.get("symbol", store.deferred_key(package_id)) or {}
    total += sum(len(entry["members"]) for entry in record.values())
  return total


def _run_search(known, config, store):
  """`search` subcommand: engine pipeline, exit 1 on refused queries."""
  gateway = service.open_gateway(config)
  engine, _ = service.query_services(config, store, gateway)
  try:
    results = engine.search(known.query,
                            known.lang,
                            limit=known.limit,
                            rewrite=not known.no_rewrite,
                            rerank=not known.no_rerank)
  except LookupError as exc:
    print(str(exc), file=sys.stderr)
    return 1
  except ValueError as exc:
    print(f"invalid query: {exc}", file=sys.stderr)
    return 2
  _emit_search_results(results, known)
  return 0


def _run_fetch_source(known, config, store):
  """`fetch-source` subcommand: text/URL resolution, exit 1 on misses."""
  _, fetcher = service.query_services(config, store, None)
  try:
    result = fetcher.fetch(known.symbol_id, include_internal_deps=known.with_deps)
  except LookupError as exc:
    print(str(exc), file=sys.stderr)
    return 1
  _emit_fetch_result(result, known)
  return 0


def _build_parsers():
  """Build the argparse CLI with all subcommands and shared options."""
  parser = argparse.ArgumentParser(
      prog="ai_librarian",
      description="Index internal/private code libraries for AI agents.")
  parser.add_argument(
      "--config-file",
      help="Path to the config file (YAML, JSON, or TOML; default: the "
      "AI_LIBRARIAN_CONFIG environment variable, else built-in defaults)")
  parser.add_argument("--config",
                      action="append",
                      dest="config_overrides",
                      metavar="CFG_PATH=VALUE",
                      help="Override parsed YAML values; CFG_PATH is a dot-separated "
                      "path into the config tree, so a.b.c=17 sets cfg['a']['b']['c']; "
                      "use a /-separated path to keep dots literal in key names; VALUE "
                      "is parsed with ast.literal_eval (plain words fall back to the "
                      "raw string); repeatable, later values win")
  parser.add_argument("--log_level",
                      default="info",
                      help="Minimum log level for stderr and the log file")
  parser.add_argument("--log_file",
                      default=None,
                      help="Also append the log to this file (same lines as stderr)")
  parser.add_argument("--log_mod_levels",
                      default=None,
                      help="Per-module log levels, comma-separated: mod.name:level,...")
  subparsers = parser.add_subparsers(dest="command", required=True)
  for name in ("index", "auto-index"):
    sub = subparsers.add_parser(name)
    sub.add_argument("targets",
                     nargs="+",
                     help="Local source path or git URL of the package(s) to index")
    sub.add_argument("--env-root",
                     default=None,
                     help="Environment folder for missing dependencies "
                     "(overrides environment.root for this run)")
    sub.add_argument("--env-policy",
                     choices=("never", "manual", "auto"),
                     default=None,
                     help="Installer policy for this run "
                     "(overrides environment.install_policy)")
    sub.add_argument("--env-build-policy",
                     choices=("never", "manual", "auto"),
                     default=None,
                     help="Build-method policy for this run "
                     "(overrides environment.build_policy)")
  search = subparsers.add_parser("search",
                                 help="Search_library: hybrid recall + LLM stages")
  search.add_argument("query", help="Natural-language query for the indexed libraries")
  search.add_argument("--lang",
                      required=True,
                      choices=LANGUAGE_TAGS,
                      help="Canonical language key of the query (mandatory)")
  search.add_argument("--limit",
                      type=int,
                      default=QUERY_SEARCH_LIMIT,
                      help="Maximum results to return")
  search.add_argument("--no-rewrite",
                      action="store_true",
                      help="Skip the LLM query-rewrite stage")
  search.add_argument("--no-rerank",
                      action="store_true",
                      help="Skip the LLM rerank stage")
  search.add_argument("--output",
                      metavar="PATH",
                      type=_output_format,
                      dest="output_format",
                      help="Write results to PATH instead of stdout; the "
                      "format is detected from the extension: .json, "
                      ".yaml/.yml, or .txt (the human-readable listing)")
  fetch = subparsers.add_parser("fetch-source",
                                help="Fetch_symbol_source: text, URL, or neither")
  fetch.add_argument("symbol_id",
                     help="Symbol id to fetch source for (from search results)")
  fetch.add_argument("--with-deps",
                     action="store_true",
                     help="Attach depth-1 cross-package internal deps")
  fetch.add_argument("--output",
                     metavar="PATH",
                     type=_output_format,
                     dest="output_format",
                     help="Write the result to PATH instead of stdout; the "
                     "format is detected from the extension: .json, "
                     ".yaml/.yml, or .txt (the human-readable listing)")
  mcp = subparsers.add_parser(
      "mcp", help="Serve the MCP server (stdio by default, or Streamable HTTP)")
  mcp.add_argument("--transport",
                   choices=("stdio", "http"),
                   default=None,
                   help="Transport for this run (overrides mcp.transport "
                   "from the config; defaults to the config value, stdio)")
  return parser


def main(argv=None):
  """CLI entrypoint: parse args, wire services, run the requested subcommand.

  Returns the process exit code (0 on success, non-zero on failure).

  This is the single place where all run-level services are constructed
  once and then shared across every subcommand. The service triangle is:

    config          -> resolved from CLI overrides > env > YAML > defaults
    store           -> IndexStore (SQLite KV + FTS5 + vec0, one file)
    gateway         -> LLMGateway (rate limiter + model stack rotation)
    websearch_*     -> optional shared transport + backends (one rate pool)
    clang_session   -> ClangSession (memoizes libclang Index/toolchain)

  The store is opened before dispatch and closed in the `finally` block
  so every subcommand gets the same connection and WAL state. Websearch
  backends are built once per run (not per package) so backend rate
  limits don't re-prime between targets.
  """
  known = _build_parsers().parse_args(argv)
  setup_logging(log_level=known.log_level,
                log_file=known.log_file,
                log_mod_levels=known.log_mod_levels)
  overrides = overrides_from_specs(known.config_overrides or [])
  config = load_config(environ=os.environ, overrides=overrides, path=known.config_file)
  # Run-scoped env overrides (index/auto-index flags): apply to the
  # in-memory config only, never written back to the config file.
  if getattr(known, "env_root", None):
    config.environment_root = os.path.abspath(os.path.expanduser(known.env_root))
  if getattr(known, "env_policy", None):
    config.environment_policy = known.env_policy
  if getattr(known, "env_build_policy", None):
    config.environment_build_policy = known.env_build_policy
  store = service.open_store(config)
  if known.command == "mcp":
    # The MCP server opens and closes its own store; serve blocks until
    # the client disconnects, so hand over after releasing ours.
    if getattr(known, "transport", None):
      # CLI flag beats the config file (same precedence as --env-policy).
      config.mcp.transport = known.transport
    store.close()
    from ai_librarian.mcp.server import serve
    serve(config)
    return 0
  tally = FailureTally()
  websearch_config, web_searcher, fetch_url_fn = _websearch_tools(config)
  gateway = service.open_gateway(config)
  # Run-level services are constructed once here and passed down:
  # one ClangSession (its backend memoizes the libclang Index and
  # toolchain prefix for the whole process).
  clang_session = ClangSession()
  # Ctrl-C / SIGTERM stop at the next package boundary instead of
  # killing a run mid-stage; the second signal force-quits.
  _shutdown_guard.install()
  try:
    if known.command == "index":
      interrupted = False
      packages = []
      for position, target in enumerate(known.targets):
        if _shutdown_guard.stop_requested:
          interrupted = True
          _LOG.warning("Shutdown: %d target(s) left for the next run",
                       len(known.targets) - position)
          break
        # Completed in a previous run -> skip; interrupted/partial ->
        # always re-done (no marker).
        if _already_indexed(store, target, config) is not None:
          _LOG.info("Skipping %s: already indexed", target)
          continue
        package = _index_one(target, config, store, tally, websearch_config,
                             web_searcher, fetch_url_fn, gateway, clang_session)
        if package is not None:
          packages.append(package)
      deferred = _count_deferred(store, (package.package_id for package in packages))
      # Exit 2: the index is search-complete but some symbols deferred;
      # a re-run repairs them (structural records survived). A hard
      # failure still wins: it falls through to the tally's exit 1.
      if deferred and not tally.failures:
        _LOG.warning(
            "%d symbol(s) deferred (LLM/embedding failure); "
            "re-run `index` to repair them", deferred)
        return 2
      if interrupted:
        return EXIT_INTERRUPTED
    elif known.command == "auto-index":
      indexed_ids = _run_auto_index(known, config, store, tally, websearch_config,
                                    web_searcher, fetch_url_fn, gateway, clang_session)
      # Interrupted beats deferred (130 vs 2): both mean "re-run to
      # finish", but the interrupted code tells the caller the stop
      # was operator-requested, not an LLM/embedding failure.
      if _shutdown_guard.stop_requested:
        return EXIT_INTERRUPTED
      deferred = _count_deferred(store, indexed_ids)
      if deferred and not tally.failures:
        _LOG.warning(
            "%d symbol(s) deferred (LLM/embedding failure); "
            "re-run `auto-index` to repair them", deferred)
        return 2
    elif known.command == "search":
      return _run_search(known, config, store)
    elif known.command == "fetch-source":
      return _run_fetch_source(known, config, store)
  finally:
    _shutdown_guard.restore()
    store.close()
  return tally.exit_code()


if __name__ == "__main__":
  sys.exit(main())
