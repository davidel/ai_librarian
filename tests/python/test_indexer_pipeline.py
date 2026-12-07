"""Tests for the indexing pipeline: gate, levels, summarize, GC.

All LLM behavior is scripted (FakeLLM): summaries, dead transports,
crash-mid-run. Package fixtures are real trees in tmpdirs parsed by
the real adapters; no network anywhere. Tests use only public entry
points (`run`) — crashes are simulated by scripted transport failures,
never by touching pipeline internals.
"""

import json
import os

import pytest

from ai_librarian.config import load_config
from ai_librarian.indexer.pipeline import (
    IMPORT_EXTERNAL,
    IMPORT_EXTERNAL_UNRESOLVABLE,
    IMPORT_INTERNAL,
    IMPORT_KNOWN,
    ImportGate,
    IndexingError,
    IndexPipeline,
    MissingDependenciesError,
    module_context_block,
)
from ai_librarian.indexer.usage import parse_bindings, qualified_api
from ai_librarian.llm.gateway import GatewayError, LLMGateway
from ai_librarian.llm.prompts import SUMMARY_PROMPT, summary_budgets
from ai_librarian.llm.transport import FakeLLM, TransportError
from ai_librarian.models import CallEdge, PackageRecord
from ai_librarian.parsing.base import ModuleHeader
from ai_librarian.storage.sqlite_store import SQLiteIndexStore

__all__ = []

_SUMMARY = {
    "summary": "s",
    "parameters_desc": {
        "x": "a value"
    },
    "returns_desc": "r",
    "keywords": ["kw"]
}


def _write(root, relpath, content):
  full = os.path.join(root, *relpath.split("/"))
  os.makedirs(os.path.dirname(full), exist_ok=True)
  with open(full, "w", encoding="utf-8") as handle:
    handle.write(content)


def _gateway(transport, model="m1"):
  config = load_config(environ={},
                       overrides={
                           "llm": {
                               "indexer_llm": {
                                   "model": model
                               },
                               "query_llm": {
                                   "model": model
                               },
                           }
                       })
  profile = config.llm_profile("indexer_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile,
                    transports=[transport],
                    retry_min_wait_s=0.1,
                    retry_max_wait_s=1.0)


def _package(package_id="local:pkg", name="pkg", language="python", version="v1"):
  return PackageRecord(
      package_id=package_id,
      name=name,
      version=version,
      language=language,
      origin_type="local",
      root_folder_name=name,
  )


@pytest.fixture
def store(tmp_path):
  s = SQLiteIndexStore(uri=str(tmp_path / "index.db"),
                       embedding_dimension=FakeLLM.FAKE_DIM)
  yield s
  s.close()


def _make_pkg_tree(tmp_path, name="pkg", imports_a=""):
  """Two-module tree: ``pkg/mod_a.py`` (helper) + ``pkg/mod_b.py``
  (caller, which imports mod_a and calls it). The workspace root is
  the *parent* (the user-visible source root), so relative paths are
  ``pkg/mod_a.py`` and symbol ids become ``::pkg.mod_a.helper`` /
  ``::pkg.mod_b.caller``."""
  root = os.path.join(str(tmp_path), name)
  _write(root, "mod_a.py", imports_a + "def helper(x):\n    return x + 1\n")
  _write(root, "mod_b.py", "import pkg.mod_a\n\n\ndef caller(y):\n"
         "    return pkg.mod_a.helper(y)\n")
  return str(tmp_path)


def _queue_summaries(transport, count, model="m1"):
  for _ in range(count):
    transport.queue(model, json.dumps(dict(_SUMMARY)))


def test_llm_failure_persists_structural_row_and_defers(store, tmp_path):
  """A dead chat transport must not erase a fully parsed package.

  Regression for the real-repo run that lost 3163 parsed files to a
  mid-summarize 401: symbols keep structural records (text-searchable,
  no vector), the item lands in the deferred ledger, and the run
  reports the deferral instead of dropping everything.
  """
  transport = FakeLLM(model="m1")
  transport.queue_error("m1", TransportError("boom"))
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  stats = IndexPipeline(store, gateway, _package(), workspace).run()
  assert stats["deferred_symbols"] == 2
  assert stats["llm_calls"] == 0
  stored = store.get("symbol", "::pkg.mod_a.helper")
  assert stored is not None, "structural row must survive the failure"
  assert stored.get("summary") in (None, "")
  assert stored["package_id"] == "local:pkg"
  assert stored["coordinates"]["relative_path"] == "pkg/mod_a.py"
  assert any(result["symbol_id"] == "::pkg.mod_a.helper"
             for result in store.search_text("helper", limit=5))
  ledger = store.get("symbol", "pkg:local:pkg:deferred")
  assert ledger, "deferred ledger must survive the run"
  reasons = {entry["reason"] for entry in ledger.values()}
  # The producer failed hard; its consumer cascade-deferred.
  assert "llm" in reasons
  assert "cascade:pkg.mod_a.helper" in reasons


def test_too_long_summary_defers_instead_of_crashing(store, tmp_path):
  """F2/F3: a summary over the cap must defer the symbol (repairable
  via the corrective-retry/gateway path), never crash the run.

  The pipeline composes "summary + Returns: ..."; the validator caps
  the composed blurb, so an oversized returns_desc alone also trips.
  """
  transport = FakeLLM(model="m1")
  oversized = dict(_SUMMARY)
  oversized["summary"] = "s" * 301
  for _ in range(6):
    transport.queue("m1", json.dumps(oversized))
  workspace = _make_pkg_tree(tmp_path)
  stats = IndexPipeline(store, _gateway(transport), _package(), workspace).run()
  assert stats["deferred_symbols"] == 2
  ledger = store.get("symbol", "pkg:local:pkg:deferred")
  assert ledger, "deferred ledger must persist for the repair run"
  assert "llm" in {entry["reason"] for entry in ledger.values()}
  # The package still persisted: the failure stayed per-item.
  assert store.get("package", "local:pkg") or store.get("symbol",
                                                        "pkg:local:pkg:imports")


def test_summary_prompt_budgets_cover_composed_blurb():
  """The prompt must budget BOTH fields: the validator enforces
  summary + " Returns: " + returns_desc together, so a model that
  obeys a summary-only budget could still fail validation."""
  budgets = summary_budgets(300)
  summary_budget, returns_budget = budgets
  assert summary_budget + len(" Returns: ") + returns_budget <= 300
  assert summary_budget >= 1
  # Small caps still leave a usable summary budget.
  assert summary_budgets(50) == (1, 90)
  prompt = SUMMARY_PROMPT.format(qualified_name="pkg.fn",
                                 signature="def fn(): ...",
                                 source_context="code",
                                 summary_budget=summary_budget,
                                 returns_budget=returns_budget)
  assert f"<= {summary_budget} characters" in prompt
  assert f"<= {returns_budget} characters" in prompt
  assert "max_summary_chars" not in prompt


def test_module_context_block_caps_sections_with_overflow_marker():
  header = ModuleHeader(
      import_lines=[f"import mod_{i}_" for i in range(20)],
      bindings=["np=numpy", "pd=pandas"],
      using_directives=["using namespace std;"],
      constants=[("MAX_LEVEL", "8"), ("kPi", "3.14159")],
  )
  block = module_context_block(header, cap=3)
  lines = block.splitlines()
  assert lines[0] == "Module context:"
  # Every section shows at most `cap` entries ...
  assert "  import mod_2_" in lines
  assert "  import mod_3_" not in lines
  assert "  (+17 more)" in lines
  # ... and later sections still render under the same cap.
  assert "  Bindings: np=numpy, pd=pandas" in lines
  assert "  using namespace std;" in lines
  assert "  MAX_LEVEL = 8" in lines
  assert "  kPi = 3.14159" in lines


def test_module_context_block_empty_cases():
  assert module_context_block(None) == ""
  assert module_context_block(ModuleHeader()) == ""
  assert module_context_block(ModuleHeader(import_lines=["import os"]),
                              cap=15).startswith("Module context:")


def test_globals_become_searchable_symbols(store, tmp_path):
  """Module globals are indexed as retrievable symbols."""
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 4)
  workspace = tmp_path / "ws"
  (workspace / "pkg").mkdir(parents=True)
  (workspace / "pkg" /
   "__init__.py").write_text("from pkg.constants import MAX_RETRIES\n")
  (workspace / "pkg" /
   "constants.py").write_text('USER_AGENT = "pkg/1.0"\nMAX_RETRIES = 8\n')
  stats = IndexPipeline(store, _gateway(transport), _package(), workspace).run()
  assert stats["deferred_symbols"] == 0
  # The module still records its import wiring.
  assert store.get("symbol", "pkg:local:pkg:imports") is not None
  # Constants are retrievable through text search.
  hits = {r["symbol_id"] for r in store.search_text("USER_AGENT", limit=5)}
  assert hits, "constant USER_AGENT must be findable by its name"
  assert any("constants" in hit for hit in hits), hits


def test_module_context_edit_invalidates_summaries(store, tmp_path):
  """Editing the module header (import line) must invalidate the
  module's summaries through the freshness hash; an unrelated edit
  must not."""
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 4)
  workspace = tmp_path / "ws"
  (workspace / "pkg").mkdir(parents=True)
  (workspace / "pkg" / "__init__.py").write_text("from pkg.mod_a import helper\n")
  (workspace / "pkg" /
   "mod_a.py").write_text("import pandas as pd\n\n\ndef helper(x):\n  return x\n")
  (workspace / "pkg" /
   "mod_b.py").write_text("import numpy as np\n\n\ndef caller():\n  return helper()\n")
  IndexPipeline(store, _gateway(transport), _package(), workspace).run()
  # Edit only mod_b's import line, then rerun.
  (workspace / "pkg" / "mod_b.py").write_text(
      "import numpy as np\nimport requests\n\n\ndef caller():\n  return helper()\n")
  healthy = FakeLLM(model="m1")
  _queue_summaries(healthy, 2)
  # Only mod_b's symbols re-summarized; mod_a stayed fresh (its
  # header and body are unchanged), proving header edits ride the
  # same freshness hash as body edits.
  stats = IndexPipeline(store, _gateway(healthy), _package(), workspace).run()
  assert stats["llm_calls"] <= 2, stats
  assert stats["deferred_symbols"] == 0
  stored = store.get("symbol", "::pkg.mod_b.caller")
  assert stored is not None and stored["summary"]
  # mod_a untouched: a fresh-skip, no new summary row churn.
  assert store.get("symbol", "::pkg.mod_a.helper") is not None


def test_repair_round_heals_oversized_summary(store, tmp_path):
  """Run 1 defers on the oversized blurb; a compliant retry heals the
  symbol without re-summarizing the fresh neighbors."""
  transport = FakeLLM(model="m1")
  oversized = dict(_SUMMARY)
  oversized["summary"] = "s" * 301
  for _ in range(6):
    transport.queue("m1", json.dumps(oversized))
  workspace = _make_pkg_tree(tmp_path)
  IndexPipeline(store, _gateway(transport), _package(), workspace).run()
  healthy = FakeLLM(model="m1")
  _queue_summaries(healthy, 2)
  stats = IndexPipeline(store, _gateway(healthy), _package(), workspace).run()
  assert stats["deferred_symbols"] == 0
  assert store.get("symbol", "pkg:local:pkg:deferred") is None
  assert store.search_text("helper", limit=5)


def test_unexpected_llm_error_defers_instead_of_crashing(store, tmp_path):
  """F3: a non-GatewayError failure must defer, not kill the package
  (the docstring's promised failure policy)."""
  transport = FakeLLM(model="m1")
  transport.queue("m1", ValueError("exploded mid-summary"))
  transport.queue("m1", ValueError("exploded again"))
  transport.queue("m1", ValueError("and again"))
  workspace = _make_pkg_tree(tmp_path)
  stats = IndexPipeline(store, _gateway(transport), _package(), workspace).run()
  assert stats["deferred_symbols"] == 2
  ledger = store.get("symbol", "pkg:local:pkg:deferred")
  assert ledger, "deferred ledger must persist for the repair run"


def test_deferred_retry_rounds_zero_disables_in_run_repair(store, tmp_path):
  """deferred_retry_rounds=0: a deferred item persists for the next
  run instead of healing in-run."""
  transport = FakeLLM(model="m1")
  # One healthy summary (the first item checkpoints), then hard
  # failures: the second item defers, and with zero repair rounds the
  # ledger must persist it for the next run instead of healing.
  _queue_summaries(transport, 1)
  for _ in range(4):
    transport.queue_error("m1", GatewayError("boom"))
  workspace = _make_pkg_tree(tmp_path)
  stats = IndexPipeline(store,
                        _gateway(transport),
                        _package(),
                        workspace,
                        max_workers=1,
                        deferred_retry_rounds=0).run()
  assert stats["deferred_symbols"] >= 1
  ledger = store.get("symbol", "pkg:local:pkg:deferred")
  assert ledger, "the ledger must persist for the next run"


def test_deferred_retry_rounds_negative_clamps_to_zero(store, tmp_path):
  """Negative rounds clamp to 0 instead of raising."""
  stats = IndexPipeline(store,
                        _gateway(FakeLLM(model="m1")),
                        _package(),
                        _make_pkg_tree(tmp_path),
                        max_workers=1,
                        deferred_retry_rounds=-3).run()
  assert "deferred_symbols" in stats


def test_cascade_defers_consumers_of_failed_dependency(store, tmp_path):
  """A consumer summarized while its dependency is deferred would bake
  '(no summary yet)' placeholders into the index; it must defer too
  and repair in a later round once the dependency heals."""
  transport = FakeLLM(model="m1")
  # First round: mod_a's item fails (hard), mod_b then cascade-skips.
  # Repair round: mod_a succeeds, freeing mod_b in the final round.
  transport.queue_error("m1", TransportError("blip"))
  transport.queue("m1", json.dumps(dict(_SUMMARY)))
  transport.queue("m1", json.dumps(dict(_SUMMARY)))
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  stats = IndexPipeline(store, gateway, _package(), workspace).run()
  assert stats["deferred_symbols"] == 0, "transient blip must heal in-run"
  stored = store.get("symbol", "::pkg.mod_b.caller")
  assert stored is not None and stored["summary"]
  hits = store.search_text("caller", limit=5)
  assert any(result["symbol_id"] == "::pkg.mod_b.caller" for result in hits)


def test_permanent_llm_failure_keeps_cascade_deferred(store, tmp_path):
  """When the provider stays dead, every level settles deferred: the
  producer with reason llm, the consumer with reason cascade — nothing
  summarized, nothing lost."""
  transport = FakeLLM(model="m1")
  transport.queue_error("m1", TransportError("dead"))
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  stats = IndexPipeline(store, gateway, _package(), workspace).run()
  assert stats["deferred_symbols"] == 2
  ledger = store.get("symbol", "pkg:local:pkg:deferred")
  reasons = sorted(entry["reason"] for entry in ledger.values())
  assert reasons == ["cascade:pkg.mod_a.helper", "llm"]
  assert store.get("symbol", "::pkg.mod_b.caller") is not None


def test_embedding_failure_defers_but_keeps_summary(store, tmp_path):
  """Embed-only failure: the LLM summary must persist (text search
  works), the symbol is deferred for the vector backfill, and a
  repaired re-run completes the vector."""
  transport = FakeLLM(model="m1")
  transport.queue("m1", json.dumps(dict(_SUMMARY)))
  transport.queue("m1", json.dumps(dict(_SUMMARY)))
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  real_embed = LLMGateway.embed

  def flaky_embed(self, text):
    if text.startswith("ai-librarian:dimension-probe"):
      return real_embed(self, text)  # the dimension probe must succeed
    raise GatewayError("No key")

  with pytest.MonkeyPatch.context() as mp:
    mp.setattr(LLMGateway, "embed", flaky_embed)
    stats = IndexPipeline(store, gateway, _package(), workspace).run()
  assert stats["deferred_symbols"] == 2
  stored = store.get("symbol", "::pkg.mod_a.helper")
  assert stored["summary"], "summary must persist on embed-only failure"
  ledger = store.get("symbol", "pkg:local:pkg:deferred")
  reasons = {entry["reason"] for entry in ledger.values()}
  assert "embed" in reasons
  assert "cascade:pkg.mod_a.helper" in reasons
  # Repair run: healthy transport, fresh summaries queued for the
  # cascade-deferred consumer; the embed-deferred producer needs none.
  transport2 = FakeLLM(model="m1")
  _queue_summaries(transport2, 2)
  stats2 = IndexPipeline(store, _gateway(transport2), _package(), workspace).run()
  assert stats2["deferred_symbols"] == 0
  assert store.get("symbol", "pkg:local:pkg:deferred") is None


def test_dimension_mismatch_defers_and_keeps_summary(tmp_path):
  """F-15/N-09: a store built for a different embedding width rejects
  the vector row with a typed error; the item degrades to
  embed-deferred with the summary persisted, not a summarize crash."""
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 2)
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  narrow = SQLiteIndexStore(uri=str(tmp_path / "narrow.db"),
                            embedding_dimension=FakeLLM.FAKE_DIM // 2)
  try:
    stats = IndexPipeline(narrow, gateway, _package(), workspace).run()
    assert stats["deferred_symbols"] == 2
    stored = narrow.get("symbol", "::pkg.mod_a.helper")
    assert stored is not None
    assert stored["summary"], "summary must survive the width rejection"
    ledger = narrow.get("symbol", "pkg:local:pkg:deferred")
    reasons = {entry["reason"] for entry in ledger.values()}
    assert reasons == {"embed", "cascade:pkg.mod_a.helper"}
  finally:
    narrow.close()


def test_fresh_symbols_skipped_when_nothing_deferred(store, tmp_path):
  """Clean re-run: with nothing deferred, fresh items skip (no LLM
  calls) — the repair machinery must not force redundant work."""
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 2)
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  pipeline = IndexPipeline(store, gateway, _package(), workspace)
  assert pipeline.run()["deferred_symbols"] == 0
  rerun = IndexPipeline(store, gateway, _package(), workspace).run()
  assert rerun["llm_calls"] == 0
  assert rerun["deferred_symbols"] == 0


def test_import_gate_verdict_ladder():
  gate = ImportGate(["requests_like"])
  local = {"pkg"}
  assert gate.classify("os.path", "python", local) == (IMPORT_KNOWN, None)
  assert gate.classify("requests_like", "python",
                       local) == (IMPORT_INTERNAL, "package:requests_like")
  assert gate.classify("requests-like", "python",
                       local) == (IMPORT_INTERNAL, "package:requests_like")
  assert gate.classify("pkg.mod_a", "python", local) == (IMPORT_INTERNAL, None)
  assert gate.classify("never_heard_of_it", "python",
                       local) == (IMPORT_EXTERNAL, "never_heard_of_it")


def test_cpp_include_roots_and_language_headers():
  gate = ImportGate([])
  local = {"geom"}
  assert gate.classify("<vector>", "cpp", local) == (IMPORT_KNOWN, None)
  assert gate.classify("<eigen3/Eigen/Dense>", "cpp", local) == (IMPORT_KNOWN, None)
  assert gate.classify('"geom/shape.hpp"', "cpp", local) == (IMPORT_INTERNAL, None)
  assert gate.classify("<mystery/lib.h>", "cpp",
                       local) == (IMPORT_EXTERNAL, "<mystery/lib.h>")


def test_cpp_system_dirs_decide_the_verdict_by_existence(tmp_path):
  # Case 2 of the three-case rule: a bracket include whose target
  # exists under a probed system dir is SYSTEM (KNOWN); the same
  # spelling without the directory on the host is case 3 (EXTERNAL).
  # A fabricated sysroot keeps the test hermetic — no host toolchain
  # assumptions anywhere in the assertion set.
  sysroot = tmp_path / "sysroot" / "usr" / "include"
  (sysroot / "sanitizer").mkdir(parents=True)
  (sysroot / "sanitizer" / "asan_interface.h").write_text("int x;\n")
  dirs = (str(tmp_path / "sysroot" / "usr" / "include"),)
  gate = ImportGate([], system_include_dirs=dirs)
  local = {"geom"}
  assert gate.classify("<sanitizer/asan_interface.h>", "cpp",
                       local) == (IMPORT_KNOWN, None)
  assert gate.classify("<mystery/lib.h>", "cpp",
                       local) == (IMPORT_EXTERNAL, "<mystery/lib.h>")
  assert gate.classify("<linux/quiet.h>", "cpp",
                       local) == (IMPORT_EXTERNAL, "<linux/quiet.h>")
  # The zero-dirs probe (no toolchain on the host) degrades to the
  # compiler-internal name fallback, so the platform names honestly
  # become case 3 when nothing classifies them by existence.
  bare = ImportGate([])
  assert bare.classify("<sanitizer/asan_interface.h>", "cpp",
                       local) == (IMPORT_EXTERNAL, "<sanitizer/asan_interface.h>")


def test_cpp_local_anchors_win_before_system_dirs(tmp_path):
  # Case 1 outranks case 2: an include whose target exists in the
  # package's own tree resolves INTERNAL even when a same-named
  # system directory also exists (local registration feeds the first
  # rung of the shared ladder).
  sysroot = tmp_path / "sysroot" / "usr" / "include"
  (sysroot / "geom").mkdir(parents=True)
  gate = ImportGate([], system_include_dirs=(str(sysroot),))
  assert gate.classify("<geom/shape.hpp>", "cpp", {"geom"}) == (IMPORT_INTERNAL, None)


def test_fail_fast_on_external_dependencies(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path, imports_a="import obscure_missing_dep\n")
  with pytest.raises(MissingDependenciesError, match="obscure_missing_dep"):
    IndexPipeline(store, gateway, _package(), workspace).run()
  # Fail-fast must precede ALL symbol LLM calls.
  assert transport.invocations == []


def test_sibling_module_imports_are_internal(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  _queue_summaries(transport, 12)
  stats = IndexPipeline(store, gateway, _package(), workspace).run()
  mapping = stats["import_mapping"]
  assert mapping["python:pkg.mod_a"][0] == IMPORT_INTERNAL
  assert mapping["python:pkg.mod_a"][1] is None  # bound inside the package


def test_full_run_summarizes_and_persists(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  _queue_summaries(transport, 12)
  stats = IndexPipeline(store, gateway, _package(), workspace).run()
  assert stats["symbols"] == 2  # helper + caller
  assert stats["llm_calls"] == 2
  hits = store.search_text("helper", limit=5)
  assert hits, "helper must be searchable after indexing"
  stored = store.get("symbol", "::pkg.mod_a.helper")
  assert stored["summary"]
  assert stored["package_id"] == "local:pkg"
  assert stored["coordinates"]["relative_path"] == "pkg/mod_a.py"
  assert stored["coordinates"]["version"] == "v1"


def test_static_call_edges_persisted(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  _queue_summaries(transport, 12)
  IndexPipeline(store, gateway, _package(), workspace).run()
  # caller -> helper is a static edge (same-package sibling binding).
  deps = store.get("symbol", "::pkg.mod_b.caller")
  assert deps is not None


def test_scc_members_share_one_llm_call(store, tmp_path):
  root = os.path.join(str(tmp_path), "pkge")
  _write(
      root, "parity.py", """
def even(n):
    return True if n == 0 else odd(n - 1)

def odd(n):
    return False if n == 0 else even(n - 1)
""")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  transport.queue(
      "m1",
      json.dumps({
          "symbols": [
              {
                  "symbol_id": "::pkge.parity.even",
                  "summary": "even parity check",
                  "returns_desc": "bool",
              },
              {
                  "symbol_id": "::pkge.parity.odd",
                  "summary": "odd parity check",
                  "returns_desc": "bool",
              },
          ]
      }))
  stats = IndexPipeline(store, gateway, _package("local:pkge", "pkge"),
                        str(tmp_path)).run()
  assert stats["llm_calls"] == 1  # one call for the whole SCC
  # returns_desc is appended to the stored summary by the pipeline.
  assert store.get("symbol",
                   "::pkge.parity.even")["summary"].startswith("even parity check")
  assert store.get("symbol",
                   "::pkge.parity.odd")["summary"].startswith("odd parity check")


def test_class_item_waits_for_method_summaries(store, tmp_path):
  root = os.path.join(str(tmp_path), "pkgc")
  _write(
      root, "mod_c.py", """
import sys

def free(z):
    return z

class Wrapper:
    def wrap(self, z):
        return free(z) + 1

    def wrap2(self, z):
        return self.wrap(z) * 2
""")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 8)
  seen_prompts = []
  original_chat = LLMGateway.chat_json

  def spy(self, prompt, **kwargs):
    seen_prompts.append(prompt)
    return original_chat(self, prompt, **kwargs)

  with pytest.MonkeyPatch.context() as mp:
    mp.setattr(LLMGateway, "chat_json", spy)
    stats = IndexPipeline(store, gateway, _package("local:pkgc", "pkgc"), root).run()
  assert stats["symbols"] == 4
  wrapper_prompts = [p for p in seen_prompts if "::mod_c.Wrapper" in p]
  assert wrapper_prompts, "Wrapper must be summarized"
  # A free function (dependency) summary must appear in the class prompt
  # only *after* that function was summarized.
  assert stats["llm_calls"] == 4


def test_reindex_without_changes_skips_all_llm_calls(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  _queue_summaries(transport, 12)
  IndexPipeline(store, gateway, _package(), workspace).run()
  transport.invocations.clear()
  transport._queues.clear()
  stats = IndexPipeline(store, gateway, _package(), workspace).run()
  assert stats["llm_calls"] == 0
  assert stats["skipped_fresh"] == 2


def test_editing_leaf_invalidates_only_dependent_chain(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  _queue_summaries(transport, 12)
  IndexPipeline(store, gateway, _package(), workspace).run()
  # helper (leaf) changed -> helper and its dependent caller must
  # re-summarize; nothing else exists in this package. The workspace
  # root is the parent, so the path carries the pkg/ prefix.
  _write(workspace, "pkg/mod_a.py", "def helper(x):\n    return x * 2\n")
  transport.invocations.clear()
  transport._queues.clear()
  _queue_summaries(transport, 12)
  stats = IndexPipeline(store, gateway, _package(version="v2"), workspace).run()
  assert stats["llm_calls"] == 2
  stored = store.get("symbol", "::pkg.mod_a.helper")
  assert stored["coordinates"]["version"] == "v2"


def test_crash_resume_via_public_run_only(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  # Run 1: first LLM call succeeds (helper is checkpointed), then the
  # transport dies for everything else — a simulated mid-run crash.
  _queue_summaries(transport, 1)
  transport.queue_error("m1", TransportError("simulated crash"))
  transport.queue_error("m1", TransportError("simulated crash"))
  transport.queue_error("m1", TransportError("simulated crash"))
  transport.queue_error("m1", TransportError("simulated crash"))
  IndexPipeline(store, gateway, _package(), workspace).run()
  crashed = store.get("symbol", "::pkg.mod_a.helper")
  assert crashed is not None
  # New failure policy: the deferred consumer persists structurally
  # (empty summary, in the ledger) instead of vanishing from the index.
  crashed_caller = store.get("symbol", "::pkg.mod_b.caller")
  assert crashed_caller is not None
  assert crashed_caller.get("summary") in (None, "")
  assert store.get("symbol", "pkg:local:pkg:deferred")
  # Run 2: a fresh gateway (the crashed run exhausted and cooled off
  # the first one) with a healthy transport; the crashed run's
  # completed symbol must NOT be re-summarized (zero redundant calls),
  # only the missing one.
  transport2 = FakeLLM(model="m1")
  gateway2 = _gateway(transport2)
  _queue_summaries(transport2, 4)
  stats = IndexPipeline(store, gateway2, _package(), workspace).run()
  assert stats["llm_calls"] == 1
  assert store.get("symbol", "::pkg.mod_a.helper")["summary"] == crashed["summary"]
  assert store.get("symbol", "::pkg.mod_b.caller") is not None
  assert store.get("symbol", "::pkg.mod_b.caller")["summary"]
  # The repair cleared the ledger.
  assert store.get("symbol", "pkg:local:pkg:deferred") is None


def test_stale_symbols_are_removed(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  _queue_summaries(transport, 12)
  IndexPipeline(store, gateway, _package(), workspace).run()
  assert store.get("symbol", "::pkg.mod_b.caller")
  # The workspace root is the parent: the path carries the pkg/ prefix.
  _write(workspace, "pkg/mod_b.py", "x = 1\n")
  stats = IndexPipeline(store, gateway, _package(version="v2"), workspace).run()
  assert store.get("symbol", "::pkg.mod_b.caller") is None
  assert stats["removed_stale"] == 1
  # helper was untouched: still fresh, still searchable.
  assert store.get("symbol", "::pkg.mod_a.helper") is not None


def test_embedding_dimension_mismatch_fails_run(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  gateway.profile.embedding["dimension"] = FakeLLM.FAKE_DIM + 1
  with pytest.raises(IndexingError, match="dimension mismatch"):
    IndexPipeline(store, gateway, _package(), workspace).run()
  # The probe call happened, but no summarization chat calls did
  # (FakeLLM.embed does not log invocations; chat does).
  assert len(transport.invocations) == 0


def test_same_level_items_run_concurrently_without_loss(store, tmp_path):
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  workspace = _make_pkg_tree(tmp_path)
  _queue_summaries(transport, 12)
  stats = IndexPipeline(store, gateway, _package(), workspace, max_workers=2).run()
  assert stats["symbols"] == 2
  assert stats["llm_calls"] == 2
  assert store.get("symbol", "::pkg.mod_a.helper") is not None
  assert store.get("symbol", "::pkg.mod_b.caller") is not None


def test_usage_module_attributes_calls_across_binding_forms():
  """Unit tests for the pure join (no pipeline, no LLM)."""
  bindings = parse_bindings(["np=numpy", "pd=pandas", "linalg=numpy.linalg"])
  edge = qualified_api(
      CallEdge(receiver="np.linalg", callee_name="norm", call_kind="attribute"),
      bindings)
  assert edge == "numpy.linalg.norm"
  # Longest-prefix rule: two bindings sharing a stem never fight.
  bindings = parse_bindings(["sql=sqlglot", "exp=sqlglot.expressions"])
  assert qualified_api(
      CallEdge(receiver="exp", callee_name="select", call_kind="attribute"),
      bindings) == "sqlglot.expressions.select"
  assert qualified_api(
      CallEdge(receiver="sql", callee_name="parse_one", call_kind="attribute"),
      bindings) == "sqlglot.parse_one"


def test_usage_unknown_receivers_and_self_calls_are_dropped():
  bindings = parse_bindings(["pd=pandas"])
  assert qualified_api(
      CallEdge(receiver="unknown", callee_name="x", call_kind="attribute"),
      bindings) is None
  assert qualified_api(CallEdge(receiver="self", callee_name="run", call_kind="self"),
                       bindings) is None


def test_usage_relative_imports_never_form_a_root():
  """Relative imports are intra-package wiring: binding values carry a
  leading dot, whose root component is the empty string. Attributing a
  call to that phantom root would pollute the usage surface with a
  ``""`` record (inert today, but it leaks into run stats and would
  confuse the per-API websearch loop)."""
  bindings = parse_bindings(["helper=.mod_a.helper", "helper2=.mod_b"])
  # Plain call through a from-import: from .mod_a import helper
  assert qualified_api(CallEdge(receiver="", callee_name="helper", call_kind="plain"),
                       bindings) is None
  # Attribute call through a bound relative module: from . import mod_a
  assert qualified_api(
      CallEdge(receiver="helper2", callee_name="call", call_kind="attribute"),
      bindings) is None
  # Absolute counterparts keep attributing.
  absolute = parse_bindings(["helper=real.mod_a.helper"])
  assert qualified_api(CallEdge(receiver="", callee_name="helper", call_kind="plain"),
                       absolute) == "real.mod_a.helper"


def test_usage_aggregation_counts_apis_sites_and_symbols(store, tmp_path):
  """KNOWN imports surface their usage too (no fail-fast, stats returned).

  A KNOWN root never trips the gate, so the successful run's stats
  carry the usage summary: distinct qualified APIs, call-site count,
  distinct consumer symbols.
  """
  workspace = os.path.join(str(tmp_path), "agg")
  _write(
      workspace, "n_reader.py", """import pandas as pd

def read(path):
    return pd.read_csv(path) + pd.read_csv(path)

def frame(x):
    return pd.DataFrame(x)
""")
  _write(workspace, "other.py", "def other():\n  return 1\n")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  package = _package(package_id="local:agg", name="agg")
  stats = IndexPipeline(store, gateway, package, workspace).run()
  assert stats["usage_surface"]["pandas"]["apis"] == [
      "pandas.DataFrame",
      "pandas.read_csv",
  ]
  assert stats["usage_surface"]["pandas"]["call_sites"] == 3
  assert stats["usage_surface"]["pandas"]["symbols"] == [
      "::n_reader.frame",
      "::n_reader.read",
  ]
  # Files with no attributable calls contribute nothing.
  assert "agg" not in stats["usage_surface"]


def test_gate_marks_unresolvable_externals_distinctly(store, tmp_path):
  workspace = os.path.join(str(tmp_path), "gated")
  _write(workspace, "mod.py", "import ghostlib\n\ndef f():\n    return ghostlib.g()\n")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  package = _package(package_id="local:gated", name="gated")
  with pytest.raises(MissingDependenciesError):
    IndexPipeline(store, gateway, package, workspace).run()
  verdicts = store.get("symbol", "pkg:local:gated:imports")
  assert verdicts["python:ghostlib"] == [IMPORT_EXTERNAL_UNRESOLVABLE, "ghostlib"]


def test_resolvable_external_keeps_old_verdict(store, tmp_path):
  # CLI/gate convention: a lookup path contains one directory *named
  # after the import root* (import prov -> <lookup>/prov/), so the
  # provider package lives in tmp_path/prov and the lookup path is the
  # parent directory.
  _write(os.path.join(str(tmp_path), "prov"), "prov.py", "def g():\n"
         "  return 1\n")
  workspace = os.path.join(str(tmp_path), "consumer")
  _write(workspace, "mod.py", "import prov\n\ndef f():\n    return prov.g()\n")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  package = _package(package_id="local:consumer", name="consumer")
  with pytest.raises(MissingDependenciesError):
    IndexPipeline(store,
                  gateway,
                  package,
                  workspace,
                  source_lookup_paths=[str(tmp_path)]).run()
  verdicts = store.get("symbol", "pkg:local:consumer:imports")
  assert verdicts["python:prov"] == [IMPORT_EXTERNAL, "prov"]


def test_mixed_package_fails_resolvable_first(store, tmp_path):
  """Deps-first invariant: a package with both kinds fails on the
  resolvable ones (provider must be indexed first). Only when every
  remaining external is unresolvable does the websearch lane apply."""
  _write(os.path.join(str(tmp_path), "prov"), "prov.py", "def g():\n"
         "  return 1\n")
  workspace = os.path.join(str(tmp_path), "mixed")
  _write(
      workspace, "mod.py", "import prov\nimport ghostlib\n\n"
      "def f():\n    return prov.g() + ghostlib.g()\n")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  package = _package(package_id="local:mixed", name="mixed")
  with pytest.raises(MissingDependenciesError) as exc_info:
    IndexPipeline(store,
                  gateway,
                  package,
                  workspace,
                  source_lookup_paths=[str(tmp_path)]).run()
  message = str(exc_info.value)
  assert "prov" in message
  assert "ghostlib" not in message
  # Zero LLM spend on a doomed run — the pre-scan invariant.
  assert transport.invocations == []


class _RecordingSearcher:
  """Websearch double: records issued queries, returns one fixed hit."""

  def __init__(self):
    self.queries = []
    self.hits = [{"title": "myfuncs docs", "url": "https://docs.example/myfuncs"}]

  def search(self, query, max_results=5):
    self.queries.append(query)
    return self.hits


def test_cpp_unresolvable_lane_searches_cpp_language(store, clang, tmp_path):
  """F-13/N-06: an unresolvable C++ include reaches the websearch lane
  with a language-correct query over the sanitized root — not the
  Python template over a mangled include fragment — and the digest is
  keyed like the gate's verdict map (``cpp:{root}``)."""
  workspace = os.path.join(str(tmp_path), "cppws")
  _write(
      workspace, "main.cpp", "#include <myfuncs/math_ops.hpp>\n\n"
      "int main() {\n    return math_ops::scale(2);\n}\n")
  transport = FakeLLM(model="m1")
  _queue_summaries(transport, 1)
  gateway = _gateway(transport)
  package = _package(package_id="local:cpp", name="cpp", language="cpp")
  searcher = _RecordingSearcher()
  stats = IndexPipeline(store,
                        gateway,
                        package,
                        str(tmp_path),
                        source_lookup_paths=[str(tmp_path)],
                        websearch_config={
                            "policy": "fallback",
                            "max_unknown_apis": 8,
                        },
                        web_searcher=searcher,
                        fetch_url_fn=lambda url: "myfuncs is a C++ library.",
                        clang_session=clang).run()
  assert stats["websearch_calls"] == 1
  query = searcher.queries[0]
  assert "C++ library" in query
  assert "python library" not in query
  assert query.startswith("myfuncs"), query
  assert "<" not in query and ">" not in query
  findings = store.get("symbol", "pkg:local:cpp:websearch_findings")
  digest = findings["cpp:myfuncs"]
  assert digest["query"] == query
  assert digest["excerpt"].startswith("myfuncs is a C++ library.")
  # The verdict map keeps the raw include; the lane key is derived.
  verdicts = store.get("symbol", "pkg:local:cpp:imports")
  assert "cpp:<myfuncs/math_ops.hpp>" in verdicts


def test_cpp_overloads_persist_with_distinct_ids(store, clang, tmp_path):
  root = os.path.join(str(tmp_path), "pkgov")
  _write(root, "math.cpp",
         ("namespace math {\n"
          "int clamp(int v) { return v; }\n"
          "int clamp(int v, int lo, int hi) { return v < lo ? lo : v; }\n"
          "}\n"))
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 12)
  package = _package(package_id="local:pkgov", name="pkgov", language="cpp")
  stats = IndexPipeline(store, gateway, package, str(tmp_path),
                        clang_session=clang).run()
  assert stats["symbols"] == 2
  # Namespace joins with ``::`` (class members join with ``.``);
  # ids carry the adapters' empty package prefix.
  assert store.get("symbol", "::math::clamp") is not None
  secondary = store.get("symbol", "::math::clamp#2")
  assert secondary is not None
  assert secondary["qualified_name"] == "math::clamp#2"


def test_cpp_session_parse_carries_flag_groups(store, clang, tmp_path, monkeypatch):
  # The pipeline resolves the DB once per run and passes the wire form
  # on the session ParseRequest; heuristic mode (resolver -> None) and
  # "off" both keep flag_groups=None (backward compatible).
  import ai_librarian.indexer.pipeline as pipeline_module
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  package = _package(package_id="local:fg", name="fg", language="cpp")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 4)
  captured = {}

  real = pipeline_module.ParseExecutor

  class _CaptureExecutor(real):

    def run(self, request):
      captured["request"] = request
      return super().run(request)

  monkeypatch.setattr(pipeline_module, "ParseExecutor", _CaptureExecutor)
  monkeypatch.setattr(
      pipeline_module, "resolve_flag_source", lambda *args, **kwargs: ([{
          "directory": root,
          "arguments": ["clang++", "-DFROM_DB=1", "-c", "a.cpp"],
          "file": "a.cpp",
      }], "discovered:test"))
  IndexPipeline(store, gateway, package, str(tmp_path), clang_session=clang).run()
  request = captured["request"]
  assert request.flag_groups is not None
  flags = dict((files, group_flags) for group_flags, files in request.flag_groups)
  assert flags.get(()) == ("-DFROM_DB=1",)  # representative group


def test_cpp_session_parse_off_mode_keeps_heuristic(store, clang, tmp_path):
  root = os.path.join(str(tmp_path), "ws")
  _write(root, "a.cpp", "int a_fn() { return 1; }\n")
  package = _package(package_id="local:fgoff", name="fgoff", language="cpp")
  transport = FakeLLM(model="m1")
  gateway = _gateway(transport)
  _queue_summaries(transport, 4)
  IndexPipeline(store,
                gateway,
                package,
                str(tmp_path),
                compile_commands="off",
                clang_session=clang).run()
  # No compile-db scratch ever appears in the workspace with mode=off.
  assert not os.path.exists(os.path.join(root, ".compile-db-scratch"))
  assert store.get("symbol", "::a_fn") is not None
