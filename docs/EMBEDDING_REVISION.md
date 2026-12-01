# Embedding design revision

Status: proposal for discussion — no code changed.
Context: findings from the 2026-12-01 e2e run (F1 capability gap) and the
question whether the neural-embedding dependency can be replaced by a
"local tokenizer + embedding table tensor" approach.

---

## 1. What embeddings are used for in ai-librarian

Exactly one thing: the **semantic channel of symbol search**.

- **Index time** (`indexer/pipeline.py`): after the LLM summarizes a
  symbol, the pipeline builds an embedding text
  (`_embedding_text`, line 1178) from
  `qualified_name + signature + summary + parse-time keywords`
  (decorators, C++ specifiers), calls `gateway.embed(...)` once per
  symbol, and stores the vector in the `symbols_vec` table.
- **Query time** (`query/engine.py`): the natural-language query is
  optionally rewritten by the query LLM (`_rewrite`), then **both**
  channels run:
  - lexical: FTS5 `search_text` over summaries/signatures/names,
  - semantic: `store.search_vector(embed(query))` over `symbols_vec`.
  Their ranked lists are fused with **Reciprocal Rank Fusion**
  (`_FUSION_K = 60`, recall width `_RECALL_LIMIT = 50` per channel),
  and an optional LLM rerank pass reorders the top candidates.
- The vector channel exists to bridge the **vocabulary gap**: a query
  phrased in user language ("publish an HTML report to a URL") must
  reach a symbol whose blurb may use different words. Verified live in
  the e2e run: that exact query ranked `report.publish` first.

Embeddings are **not** used for: dependency resolution, import gating,
package identity, or storage of source text.

---

## 2. Current architecture (facts, with code anchors)

| Aspect | Behavior | Where |
|---|---|---|
| Dimension | Fixed at store creation; config default **768** (`DEFAULT_EMBEDDING_DIMENSION`); one **probe** call per pipeline run must return exactly that width or indexing aborts loudly | `config.py:36`, `service.py:57`, `pipeline.py:797` (`_probe_embedding_dimension`) |
| Storage | sqlite-vec `vec0` virtual table with fixed width; mismatched vectors are rejected at upsert | `sqlite_store.py:148-153, 310-314` |
| Embedding text | name + signature + summary + keywords (parse-time), ~200-400 tokens typical | `pipeline.py:1178` |
| Transport | `LLMGateway.embed` uses **the same model stack entries as chat**, rotating left-to-right with cool-off on transport errors; no per-entry capability tag | `gateway.py:334-352` |
| Profile config | Only `embedding.dimension` is read from the profile; **no way to name a different model for embeddings** (finding **F1**) | `config.py:216` |
| Degradation | Query path: embed failure logs a warning and **skips the vector channel** (lexical still answers). Index path: embed failure defers the symbol (repairable), but a gateway-wide failure at the probe kills the package (observed pre-workaround) | `engine.py:183-187`, `pipeline.py:855+` |

Live-verified provider facts (2026-12-01):

- **Ollama fork 0.40.19** at `0.0.0.0:35503`: chat models (mimo-v2.6,
  qwen3.6…) do **not** serve embeddings; embedding models
  (`nomic-embed-text`, dim **768**) do, on both `/api/embed` and the
  OpenAI-compatible `/v1/embeddings`. The error text is per-model
  capability, not a server toggle.
- **OpenAI**: serves `/v1/embeddings` natively
  (`text-embedding-3-small` = 1536d, `large` = 3072d; both support
  Matryoshka truncation via a `dimensions` parameter).
- **OpenRouter**: added an OpenAI-compatible `/v1/embeddings`
  (Oct-Nov 2025) with slugs like `openai/text-embedding-3-small`,
  `cohere/embed-5-fast`, `google/gemini-embedding-2` plus free
  variants; embedding slugs are **disjoint from chat slugs** and
  embedding models do not appear in the normal `/v1/models` listing.
- Consequence for both hosted providers: the *profile* must be able to
  point chat and embeddings at **different models** — the missing F1
  capability, independent of which option below is chosen.

---

## 3. Requirements any replacement must satisfy

1. **Fixed width** match to the store (768 today; the store is created
   with the width from config, and the probe enforces it per run).
2. **Determinism** for a given text (the freshness machinery re-embeds
   only when the summary hash changes; a non-deterministic embedder
   would make caches untrustworthy).
3. **Batch-free, small payloads**: one short text per symbol; thousands
   per mid-size repo, not millions.
4. **No key/secret handling** in the sandbox (superproxy pattern).
5. **Graceful absence**: search must still answer when embeddings are
   unavailable (already true at query time).
6. Bounded CPU for the local options (indexing already runs an LLM per
   symbol; the embedder should never dominate runtime).

---

## 4. Option A — keep neural embeddings (status quo, plus F1 fix)

- Chat and embedding models configured **per lane** in the profile:
  e.g. `chat: mimo-v2.6` + `embedding: {model: nomic-embed-text}` on
  the Ollama fork; `chat: anthropic/...` +
  `embedding: openai/text-embedding-3-small, dimensions=768` on
  OpenRouter (Matryoshka truncation keeps the store width at 768).
- Gateway gains a per-entry capability route: `embed()` tries entries
  flagged embedding-capable; `chat()` tries chat-capable ones.
- Pros: best recall on true synonymy ("print to stdout" → `log.info`);
  provider-managed quality; zero local CPU.
- Cons: external dependency for indexing (cannot complete offline);
  provider drift (models deprecated, dims change); cost per symbol;
  F1 plumbing required regardless.

## 5. Option B — local tokenizer + embedding-table tensor (your proposal)

Mechanics of a deterministic table embedder:

1. **Tokenize** the embedding text locally: lowercase, split on
   non-alphanumerics, plus **character 3-5-grams** to survive typos and
   camelCase (`slugify` → `slo`, `lug`, `gif`, `ify`…).
2. **Hash** every token/n-gram into a table row
   `row = hash(token) % 768` (or into a wider table projected to 768).
3. **Weight** rows: IDF-style weighting (rare tokens matter more than
   `def`/`return`) and n-gram discounting; optionally a small bundled
   **synonym table** (`publish→post→send`, `url→endpoint→sink`) to add
   a controlled slice of semantic behavior without any model.
4. **Pool** the weighted one-hot rows into one vector, then L2-normalize
   so cosine similarity works exactly like today.

Sub-variants: **B1** unigram hash only; **B2** + char n-grams
(recommended minimum); **B3** + bundled synonym table (~1-2k curated
pairs for code vocabulary). All produce exactly 768 dims, pure local
tensor ops (numpy/torch CPU), ~microseconds per symbol.

What it captures vs what it cannot:

- Captures: exact and fuzzy **lexical overlap**, sub-word similarity
  (`publishHTML` ↔ `publish_html`), multi-field matching across
  name/signature/summary/keywords.
- Cannot capture: **pure synonymy with zero token overlap** ("how do I
  print to stdout" vs a summary saying "writes a line to the standard
  error-adjacent log handle"). Today the **query rewriter** already
  converts user phrasing into code vocabulary before retrieval — which
  shrinks exactly this residual gap; the two features are complementary
  and should be evaluated together.

Pros: fully offline indexing; zero marginal cost; deterministic;
dimension-exact; no F1 surface (no remote embed model at all); aligns
with the superproxy threat model (nothing to leak).
Cons: strictly weaker semantics than A; synonym table is hand-maintained;
quality depends on blurb wording (same as FTS, but fuzzier).

## 6. Option C — keyword-only (drop the vector channel)

- Remove vector writes and the semantic channel; RRF fuses the FTS
  channel with (optionally) the trigram/fuzzy channel already available
  in FTS5.
- Pros: simplest; removes the probe, the store vector table, and the
  whole dependency class.
- Cons: loses the fuzzy channel entirely; recall collapses to exact
  token matching (mitigated only by the rewriter); hardest to reintroduce
  later (store schema migration).

## 7. Option D — layered hybrid (A primary, B fallback; or B default)

- Profile declares `embedding.mode: neural | local | auto`.
- `auto`: use the neural transport when reachable (probe), else fall
  back to B at index time; query time always embeds with the same mode
  that indexed the stored vectors — **requires storing the mode per
  package** in the kv layer, else vectors from different embedders are
  compared against each other (they are not comparable).
- This is the only option that mixes embedders, and that comparability
  constraint is the real cost: a mixed-mode index has per-package vector
  spaces, and RRF fusion still works (ranking is per-package anyway) but
  cross-package semantic ranking degrades to lexical.

---

## 8. Evaluation plan (before swapping anything)

Build a tiny golden query set (~20 queries over the demo repo and one
real package), score recall@5 per option:

- lexical-only vs B2 vs A (neural);
- each combined with rewrite on/off (the rewriter's contribution);
- latency and CPU per 1k symbols for B.

Decision criteria: recall delta that matters is only where B/C lose to A
**after** rewriting; ops cost of A is the counterweight.

---

## 9. Migration notes (independent of the choice)

- Store width stays a creation-time constant; any embedder must emit it.
- The pipeline probe generalizes naturally: it pins whatever transport
  the profile names.
- F1 fix (per-lane capability routing in the gateway/config) is
  **required by A/D**, optional for B/C — but B/C also *delete* the
  probe-failure-kills-package failure mode seen in the run.
- Query path already survives a missing embedder (channel skip), so B/C
  degrade gracefully by construction.

## 10. Recommendation

Implement **B2** as a first-class `LocalTableEmbedder` transport, and
evaluate A-vs-B2 on the golden set with the rewriter on. If B2 stays
within a few points of A on recall@5, prefer B2 as the default profile
(`embedding.mode: local`) with `neural` opt-in (F1 plumbing) for users
who want maximum recall — indexing then works offline by default, and
the Ollama-fork/OpenRouter embedding-model headache disappears from the
critical path. Keep C only as a possible future simplification if the
golden set shows the rewriter alone carries the recall.

## Appendix — today's live evidence (2026-12-01 e2e run)

- Indexing completed with nomic-embed-text@768 through the shim; the
  probe accepted it; all vectors stored.
- mimo (thinking model) chat worked via the shim; its `reasoning` field
  is separate from `content`, so JSON summarization was unaffected.
- A gateway-wide embed failure (pre-shim) aborted packages at the probe
  — the concrete failure mode that motivates graceful local options.
- OpenRouter embeddings exist but with disjoint slugs and default dims
  (1536/3072) vs our 768 — a live trap for `mode: neural` users.

---

## Addendum — reflections from the 2026-12-02 OpenRouter run

Status: discussion material for the follow-up session — no code changed.

The second e2e run indexed the demo repo with OpenRouter free-tier chat
models while embeddings stayed on the local Ollama fork, carried by a
throwaway HTTP shim (promoted to `scripts/e2e2/ollama_shim.py`): one
OpenAI-compatible endpoint at `127.0.0.1:18622` that splits chat
(`->` superproxy `/openrouter`, 40 req/min global ceiling) from
embeddings (`->` Ollama `/api/embed`, nomic-embed-text). The shim
exists only because a profile has **one** `base_url`/stack that the
gateway shares between chat and embed (`gateway.py` embed() rotates the
identical entries as chat()); removing it is either Option A's F1
plumbing or a B/C choice that deletes the second upstream.

### B.0 — Option B has two flavors; they are different products

- **B-hash (B1-B3 above):** tokenize + hash into a 768-row table.
  *Nothing to fetch* — the "tokenizer" is our own code and the tensor
  is computed at runtime. Ships as ~60 lines of numpy and no artifacts.
- **B-pretrained:** a real tokenizer plus a real static embedding
  matrix (no transformer at inference — lookup + pooling only). Needs
  a vendored or lazily-fetched artifact (see B.2). Strictly stronger
  semantics than B-hash, still fully offline at query/index time.

The open question "where do we fetch the tokenizer+embedding tensor?"
applies only to the second flavor.

### B.1 — Candidate pretrained artifacts

| artifact | size (int8/fp16) | dim | tokenizer | code-vocab fit | notes |
|---|---|---|---|---|---|
| **model2vec `potion-base-8M`** (minishlab, MIT) | ~8 / ~16 MB | 256 | BERT WordPiece (30k) | good subword handling | a distilled static table; teacher-level quality at ~0 compute; the canonical "tokenizer + tensor" |
| **GPT-2 `wte.weight` + tokenizer.json** | ~39 / ~77 MB | 768 native | BPE 50k | mediocre (prose vocab) | the only natively-768 option; weak code semantics |
| GloVe 6B.300 / fastText cc.en.300 | 822 MB / 6.6 GB | 300 | text files / own | poor | fastText has char n-grams (good) but impractical size |
| **self-distilled table** | our choice | our choice | inherited | best | run model2vec distillation **once, offline/CI-side** against a strong teacher (nomic or any neural embedder) over a *code-flavored* corpus → a custom table that knows `slugify`, camelCase, docstring-ese |

Notes:

- The 256→768 problem is cosmetic: tiling a 256-dim vector 3× is
  **cosine-preserving** (`cos(repeat(a,3), repeat(b,3)) = cos(a,b)`),
  so an existing 768-wide store works unchanged — or width stays a
  creation-time constant read from config, as today.
- Self-distillation is the highest-upside variant: the artifact is
  ours, code-tokenizer-aware, and the distillation step needs no
  runtime dependency — only a one-off offline job whenever we want to
  refresh the teacher.

### B.2 — Fetch policy under our constraints

- **Source:** Hugging Face Hub public `resolve` URLs
  (`huggingface.co/<repo>/resolve/<revision-sha>/<file>`); **no auth**
  for public models, so the superproxy/no-secrets threat model is
  untouched.
- **Pin by revision SHA + sha256** in code/config — "fetch" must be
  reproducible, never "latest"; integrity-check on write and validate
  the tensor shape; the pipeline probe (which already enforces width)
  pins the loader exactly like it pins a remote embedder today.
- **Cache layout:** `~/.cache/ai-librarian/embeddings/<model>-<sha>/`,
  lazily fetched on first embed use. The browser-fingerprint HTTP seam
  in `websearch/http.py` (`browser_headers()`) is already a plain-HTTPS
  client the HF CDN accepts — no new transport needed.
- **Air-gapped/CI:** vendor the int8 tensor (~8 MB for potion-8M; LFS
  or a wheel extra) so the fetch path is optional. Recommended policy:
  **hybrid** — vendored for the bundled default model, lazy-download as
  the generic mechanism for other models.
- Config reminder: profiles are **YAML** (nested `embedding:` block),
  never TOML.

### B.3 — The eval can run today, offline, for free

B-hash vectors are deterministic functions of the embedding text, and
the embedding text is derived from **stored summaries** — so the whole
comparison can be run against the existing `index.db` with **zero LLM
calls**: recompute vectors offline from the DB, rescore the same
queries.

Proposed legs (golden set = the rig's 15-query set + expected-symbol
map, which is also a candidate for committing as a fixture):

1. **A** — nomic (current baseline: 14/15).
2. **B2** — hash + char 3-5-grams (B-hash flavor).
3. **C** — vector channel dropped, lexical/trigram only.
4. *(optional)* **B-pretrained** — potion-8M, added only if B-hash
   lags where it matters.

All legs with the rewriter on, plus a rewrite on/off toggle to isolate
the rewriter's contribution (per §8).

Implementation pitfalls to encode in the eval and any later product
code:

- **Use `hashlib`, never Python's `hash()`** — the builtin is salted
  per-process (`PYTHONHASHSEED`) and would silently invalidate every
  stored vector.
- Determinism requirement (§3.2) makes B-hash trivially compliant;
  B-pretrained is compliant as long as the artifact is pinned.
- Switching embedders changes the vector space: reindex required
  (trivial in the rig, a real migration note for users — same as any
  dimension change today).
- **Success criterion:** B-hash must beat **C**, not merely approach
  A. If the B-hash-vs-C delta is ~0 after rewriting, prefer C's
  simplicity — the vector channel earns its complexity only when the
  fuzzy channel adds recall the FTS+trigram channel cannot.

### A-side note (for completeness)

If A/F1 plumbing is chosen instead (or as the opt-in end-state), the
shim's remaining jobs map cleanly onto product features:

- per-profile nested `embedding:` lane in YAML (model, base_url,
  api_key — empty allowed only on this lane —, dimension,
  requests_per_minute);
- an "ollama" embed dialect in the transport (POST `/api/embed`,
  re-key `{"embeddings": [[...]]}` — the shim's `_extract` logic moved
  to where it belongs);
- a **second rotation stack** in the gateway: `embed()` rotates the
  embedding entries, `chat()` the chat entries, independently. Side
  benefit (lane isolation): today a dead embedding endpoint burns the
  chat models' cool-offs while rotating through them; split lanes make
  an embed outage degrade to keyword-only search without touching chat
  rotation state;
- the shim's 40/min free-tier ceiling is already native: the gateway's
  per-endpoint token bucket enforces `requests_per_minute` across all
  stack entries sharing the superproxy URL.

Rough size if we ever build it: ~135 lines across config/transport/
gateway/service + config and rotation tests — a focused day.

### Updated recommendation

Keep §10's end-state (B as default, neural as opt-in behind F1), but
gate it on the B.3 eval: run the three legs offline first; add the
potion-8M leg only if B-hash shows a real gap; decide between
B-hash-default and C on whether the vector channel beats the rewriter-
equipped FTS channel at all.
