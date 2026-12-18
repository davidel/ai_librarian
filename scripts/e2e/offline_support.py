"""Offline support for the unified e2e runner.

Stub transport (public FakeLLM seam) + exporter that snapshots the
index store for ground-truth comparison. The snapshot goes through the
public IndexStore API only (scan/dependencies/kind_size), so any
backend implementing the base interface — SQLite or Postgres — can be
snapshotted identically.

Offline plumbing for the unified runner (stub gateway + store snapshot).
"""

import hashlib
import json

from ai_librarian.config.loader import load_config
from ai_librarian.llm.gateway import LLMGateway
from ai_librarian.llm.transport import FakeLLM


def _extract_members(prompt):
  """Target ids are the `### {symbol_id} (kind)` source-block headers."""
  members = []
  pending = None  # id being accumulated across wrapped header lines
  for line in prompt.splitlines():
    if pending is not None:
      pending += " " + line.strip()
      if line.rstrip().endswith(")"):
        members.append(pending.rsplit(" (", 1)[0])
        pending = None
      continue
    if line.startswith("### "):
      body = line[4:]
      if body.rstrip().endswith(")") and "(" in body:
        members.append(body.rsplit(" (", 1)[0])  # `### <id> (kind)`
      else:
        pending = body  # wrapped template id; kind suffix comes later
  if pending is not None:
    members.append(pending)  # malformed header; surface it loudly below
  return members


class StubTransport(FakeLLM):
  """Offline stand-in: valid summaries, no LLM, no network.

  Answers both summary schemas the pipeline uses: flat
  ({summary, returns_desc, keywords}) for single-symbol items and
  batch ({"symbols": [...]}) for cluster items, keyed on the
  `### <id> (kind)` source-block headers in the prompt.
  """

  def chat(self,
           prompt,
           system=None,
           temperature=None,
           max_tokens=None,
           json_mode=False):
    members = _extract_members(prompt)
    if len(members) == 1:
      payload = {
          "summary": "structural-only summary",
          "returns_desc": "",
          "keywords": []
      }
    else:
      payload = {
          "symbols": [{
              "symbol_id": mid,
              "summary": "structural-only summary",
              "returns_desc": "",
          } for mid in members]
      }
    return json.dumps(payload)

  def embed(self, text):
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    scale = float(self.FAKE_DIM)
    return [digest[i] / scale for i in range(self.FAKE_DIM)]


def offline_gateway():
  """LLMGateway over the stub transport; same profile shape as tests."""
  config = load_config(environ={},
                       overrides={
                           "llm": {
                               "indexer_llm": {
                                   "model": "m1"
                               },
                               "query_llm": {
                                   "model": "m1"
                               },
                           }
                       })
  profile = config.llm_profile("indexer_llm")
  profile.embedding["dimension"] = FakeLLM.FAKE_DIM
  return LLMGateway(profile,
                    transports=[StubTransport(model="m1")],
                    retry_min_wait_s=0.1,
                    retry_max_wait_s=1.0)


def store_snapshot(store):
  """Read symbols + edges through the public IndexStore seam.

  Works for any backend implementing the base interface: `scan` for
  the KV blobs, `dependencies` for the callee edges. Same payload
  shape the SQLite-file reader produced, so ground-truth comparisons
  are unchanged.
  """
  symbols = []
  edges = []
  for rec in store.scan("symbol"):
    # The KV table also holds `pkg:...` and `index:...` records;
    # symbol records are the ones carrying a symbol_id field.
    if "symbol_id" not in rec:
      continue
    symbols.append(rec)
    edges.extend(
        [rec["symbol_id"], dep] for dep in store.dependencies(rec["symbol_id"]))
  counts = {"symbols": len(symbols), "edges": len(edges)}
  return {
      "symbols": symbols,
      "edges": edges,
      "counts": counts,
      "errors": [],  # parse errors surface in run stats, not the store
  }
