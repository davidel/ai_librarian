"""Schema + referential-integrity tests for the e2e3 ground truth.

Protects fixture curation: every YAML under scripts/e2e3/ground_truth/
must carry the required keys with sane types, and every cross-
reference (headline ids, anchor edges, verdicts, zero-symbol paths)
must be internally consistent. Fixtures are validated against the
store snapshots they were curated from (public JSON exports, no
module internals).
"""

import glob
import json
import os

import pytest
import yaml

GT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                      "scripts", "e2e3", "ground_truth")

EXPORTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                       ".chatty", "scratch", "e2e3", "exports")

# Every verdict value must be one of the gate's classes (kept as
# strings here to avoid coupling the schema test to pipeline enums).
VERDICTS = {"INTERNAL", "KNOWN", "EXTERNAL", "EXTERNAL_UNRESOLVABLE"}


def _gt_paths():
  paths = sorted(glob.glob(os.path.join(GT_DIR, "*.yaml")))
  assert paths, "ground truth directory must not be empty"
  return paths


def _fixture_name(path, gt):
  """Fixture id from the file stem (fmt.yaml -> 'fmt')."""
  return os.path.splitext(os.path.basename(path))[0]


def _snapshot_name(path, gt):
  """Snapshot exported by run_offline.py: snapshot_<name>.json."""
  return os.path.join(EXPORTS, f"snapshot_{_fixture_name(path, gt)}.json")


@pytest.mark.parametrize("path", _gt_paths())
class TestGroundTruthSchema:

  def test_required_top_level_keys(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    for key in ("sha", "language", "workspace", "expected_files_present",
                "headline_symbols", "store", "dep_tree_hash_stable"):
      assert key in gt, f"{path} missing required key {key!r}"
    assert isinstance(gt["sha"], str) and len(gt["sha"]) == 40
    assert gt["language"] in ("python", "cpp", "sv")
    assert isinstance(gt["expected_files_present"], list)
    assert all(isinstance(f, str) for f in gt["expected_files_present"])
    assert isinstance(gt["dep_tree_hash_stable"], bool)

  def test_headline_symbols_prefixed(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    for sym in gt["headline_symbols"]:
      # Store ids are `{package_id}|{qualified_name}`; the fixture's
      # own package is `local:<stem>`, deps carry their own prefix.
      assert "|" in sym and not sym.startswith("|"), (f"{sym!r} must be store-prefixed")

  def test_anchor_edges_wellformed(self, path):
    """Anchor edges are pairs of distinct, non-dangling store ids."""
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    for pair in gt.get("anchor_edges", []):
      assert isinstance(pair, list) and len(pair) == 2, (
          f"anchor edge {pair!r} must be a [src, dst] pair")
      src, dst = pair
      assert "|" in src and "|" in dst, (
          f"anchor endpoints must be store-prefixed: {pair!r}")
      assert src != dst, f"anchor self-loop: {src!r}"

  def test_import_verdicts_shape(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    verdicts = gt.get("import_verdicts", {})
    assert isinstance(verdicts, dict)
    for key, verdict in verdicts.items():
      assert isinstance(key, str) and ":" in key
      lang, _ = key.split(":", 1)
      assert lang == gt["language"], f"verdict {key!r} wrong language"
      assert verdict in VERDICTS, f"verdict {verdict!r} unknown"

  def test_allowed_zero_symbols_path_shape(self, path):
    """Paths are store-relative: '<package>/<file>' or bare file."""
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    for rel in gt.get("allowed_zero_symbols", []):
      assert rel.endswith((".py", ".h", ".hpp", ".cpp", ".cc", ".cxx", ".sv", ".svh",
                           ".v", ".vh")), (f"{rel!r} must be a source file")
      assert not rel.startswith("/") and ".." not in rel.split("/"), (
          f"{rel!r} must be a relative store path")

  def test_store_minima_positive(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    store = gt["store"]
    assert store["symbols_min"] > 0
    assert store["edges_min"] > 0

  def test_completion_markers_and_idempotency_keys(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    store = gt["store"]
    if store.get("completion_markers"):
      assert gt["dep_tree_hash_stable"], (
          "completion markers require stable dep tree hashing")
    for key in store.get("idempotent_stats_keys", []):
      assert isinstance(key, str)

  def test_parse_error_threshold_non_negative(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    assert gt.get("parse_error_threshold", 0) >= 0


@pytest.mark.parametrize("path", _gt_paths())
class TestGroundTruthAgainstSnapshot:

  def test_headline_symbols_exist_in_snapshot(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    snap_path = _snapshot_name(path, gt)
    if not os.path.exists(snap_path):
      pytest.skip(f"no exported snapshot for {_fixture_name(path, gt)}")
    with open(snap_path) as fh:
      snap = json.load(fh)
    ids = {s["symbol_id"] for s in snap["symbols"]}
    for sym in gt["headline_symbols"]:
      assert sym in ids, f"headline {sym!r} not in {snap_path}"

  def test_anchor_edges_exist_in_snapshot(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    snap_path = _snapshot_name(path, gt)
    if not os.path.exists(snap_path):
      pytest.skip(f"no exported snapshot for {_fixture_name(path, gt)}")
    with open(snap_path) as fh:
      snap = json.load(fh)
    edges = {(a, b) for a, b in snap["edges"]}
    for src, dst in gt.get("anchor_edges", []):
      assert (src, dst) in edges, f"anchor {src}->{dst} not an edge"

  def test_symbol_minima_met_by_snapshot(self, path):
    with open(path) as fh:
      gt = yaml.safe_load(fh)
    snap_path = _snapshot_name(path, gt)
    if not os.path.exists(snap_path):
      pytest.skip(f"no exported snapshot for {_fixture_name(path, gt)}")
    with open(snap_path) as fh:
      snap = json.load(fh)
    assert snap["counts"]["symbols"] >= gt["store"]["symbols_min"], (
        "blessed snapshot fell below the curated minimum")
    assert snap["counts"]["edges"] >= gt["store"]["edges_min"], (
        "blessed snapshot fell below the curated edge minimum")
