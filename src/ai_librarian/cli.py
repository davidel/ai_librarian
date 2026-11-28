"""CLI entrypoint: `python -m ai_librarian.cli index <target>`.

Subcommands (Phase 3 scope; query commands land with Phase 4):

* ``index`` — acquire + index one package (local path or git URL).
* ``auto-index`` — recursive DAG indexing: unresolved EXTERNAL
  dependencies of already-indexed packages become new targets, located
  via configured source roots, until a fixpoint (or the
  ``auto_index_max_packages`` cap stops the run, reporting the
  remaining count).

Exit semantics (the failure policy): individual package failures are
logged + tallied, the run continues; a non-empty tally exits 1.
``MissingDependenciesError`` without ``--auto-index`` is also a
tallied failure (the operator must extend the registry, index the
provider first, or enable recursion).
"""

import argparse
import logging
import os
import sys

from ai_librarian.config import load_config
from ai_librarian.indexer.install_spec import generate_install_spec
from ai_librarian.indexer.pipeline import (
    IMPORT_EXTERNAL,
    IndexPipeline,
    MissingDependenciesError,
)
from ai_librarian.indexer.source_loader import (
    SourceLoadError,
    cleanup_loaded_source,
    load_source,
)
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.logging_setup import FailureTally, setup_logging

_LOG = logging.getLogger("ai_librarian.cli")


def _open_store(config):
  """Open the index store with the profile's embedding dimension.

  The vec0 table width must match the transports' output; the profile
  dimension is the configured truth the pipeline probe enforces.
  """
  from ai_librarian.storage.base import open_index_store
  try:
    dimension = config.llm_profile("indexer_llm").embedding_dimension
  except Exception:  # no indexer profile configured: store-only use
    dimension = None
  return open_index_store(config.index_store_uri, embedding_dimension=dimension)


def _open_gateway(config):
  return LLMGateway(config.llm_profile("indexer_llm"))


def _replace_install_spec(package, install_spec):
  """PackageRecord with the generated InstallSpec attached."""
  return type(package)(**{
      **package._asdict(),
      "install_spec": install_spec,
  })


def _index_one(target, config, store, tally, defer_missing=False):
  """Acquire, install-spec, pipeline-index one target; returns package.

  Failure policy: every failure is logged + tallied, never raised.
  ``defer_missing`` (auto-index's discovery passes) logs a
  missing-dependencies result without tallying it — the retry pass
  decides the final outcome, and only *that* outcome counts.
  """
  _LOG.info("indexing %s", target)
  loaded = None
  try:
    loaded = load_source(target, source_roots=config.source_lookup_paths)
  except SourceLoadError as error:
    tally.record("source-load", f"{target}: {error}")
    return None
  try:
    package = loaded.package
    install_spec = generate_install_spec(_open_gateway(config),
                                         package,
                                         loaded.manifests,
                                         workspace_root=loaded.workspace_path)
    package = _replace_install_spec(package, install_spec)
    pipeline = IndexPipeline(store, _open_gateway(config), package,
                             loaded.workspace_path)
    stats = pipeline.run()
    _LOG.info("indexed %s: %s symbols, %s llm calls", package.package_id,
              stats.get("symbols", "?"), stats.get("llm_calls", "?"))
    return package
  except MissingDependenciesError as error:
    if not defer_missing:
      tally.record("missing-dependencies", str(error))
    else:
      _LOG.info("deferring %s: %s", target, error)
    return None
  except Exception as error:  # failure policy: tally, keep going
    tally.record("indexing", f"{target}: {error}")
    return None
  finally:
    if loaded is not None:
      cleanup_loaded_source(loaded)


def _resolve_cli_target(candidate, config):
  """Map a dependency name to an indexable target.

  Source roots are searched for a directory named after the candidate;
  URL-shaped targets pass through unchanged. None = unlocatable.
  """
  if "://" in candidate or candidate.startswith("git@"):
    return candidate
  for root in config.source_lookup_paths:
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
  for root in config.source_lookup_paths:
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
  """
  verdicts = store.get("symbol", f"pkg:{package_id}:imports") or {}
  candidates = []
  for raw, verdict in sorted(verdicts.items()):
    # Stored verdicts are [verdict, target] lists; the first element
    # is the classification, the second the unresolved target.
    if verdict[0] != IMPORT_EXTERNAL:
      continue
    # Import-mapping keys are language-prefixed; the dependency name
    # is what follows (``python:mylib`` -> ``mylib``).
    name = raw.split(":", 1)[1] if ":" in raw else raw
    target = _resolve_cli_target(name, config)
    if target is None:
      _LOG.info("no source root contains %r; skipped", name)
      continue
    candidates.append((name, target))
  return candidates


def _run_auto_index(args, config, store, tally):
  """Recursive DAG indexing up to the MAX_PACKAGES cap.

  Two-phase rounds: a round indexes every queued target, tolerating
  missing-dependency failures (deferred); then each round discovers
  new EXTERNAL names, maps them to source-root targets, and queues
  another round so providers land before their consumers re-try.
  The visited set deduplicates; the cap bounds total indexings.
  """
  queue = list(args.targets)
  deferred = set()
  visited = set()
  indexed_ids = set()
  cap = max(1, config.auto_index_max_packages)
  while queue:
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
    package = _index_one(target, config, store, tally, defer_missing=True)
    if package is None:
      # A deferred target still reveals its externals: the pipeline
      # persisted the failed run's import verdicts, so the providers
      # are discovered now and land before the retry pass.
      package_id = _package_id_for(target, config)
      for _raw, dep_target in _discover_externals(config, store, package_id):
        if dep_target not in visited:
          queue.append(dep_target)
      deferred.add(target)
      continue
    indexed_ids.add(package.package_id)
    for _raw, dep_target in _discover_externals(config, store, package.package_id):
      if dep_target not in visited:
        queue.append(dep_target)
  # Retry pass: providers may now make deferred consumers indexable;
  # here a *final* missing-dependencies failure tallies for real. The
  # retry is allowed even at the cap: it never indexes a *new*
  # package, it completes one this run already attempted.
  for target in sorted(deferred):
    package = _index_one(target, config, store, tally)
    if package is not None:
      indexed_ids.add(package.package_id)
  return indexed_ids


def _build_parsers():
  parser = argparse.ArgumentParser(
      prog="ai_librarian",
      description="Index internal/private code libraries for AI agents.")
  parser.add_argument("--config", help="path to a TOML config file")
  parser.add_argument("--log_level", default="info")
  parser.add_argument("--log_file", default=None)
  parser.add_argument("--log_mod_levels", default=None)
  subparsers = parser.add_subparsers(dest="command", required=True)
  for name in ("index", "auto-index"):
    sub = subparsers.add_parser(name)
    sub.add_argument("targets", nargs="+", help="local path or git URL")
  return parser


def main(argv=None):
  parser = _build_parsers()
  known = parser.parse_args(argv)
  setup_logging(log_level=known.log_level,
                log_file=known.log_file,
                log_mod_levels=known.log_mod_levels)
  config = load_config(environ=os.environ, overrides={}, path=known.config)
  store = _open_store(config)
  tally = FailureTally()
  try:
    if known.command == "index":
      for target in known.targets:
        _index_one(target, config, store, tally)
    elif known.command == "auto-index":
      _run_auto_index(known, config, store, tally)
  finally:
    store.close()
  return tally.exit_code()


if __name__ == "__main__":
  sys.exit(main())
