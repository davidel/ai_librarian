# Ask the LLM Which APIs It Knows: Defer Instead of Fail

## Status

Proposal. Not implemented.

> **Note:** This plan may not be fully valid after the per-API websearch + global cache design landed 2026-12 (git `f3840de`). The only idea from this document that we will likely pursue is the **"unknown_api" LLM tagging** during summarization — letting the LLM self-report which external APIs it doesn't know, so those symbols can be deferred instead of failing. The broader "curate-known registry via live LLM/websearch" idea from this doc is superseded by the per-API websearch + global cache approach.

## Motivation

Today the import gate classifies every import/include root as:

* `INTERNAL` — package-internal or already-indexed package
* `KNOWN` — ecosystem registry, Python stdlib, or C++ language headers
* `EXTERNAL` — local source found under lookup paths, package not yet indexed → `MissingDependenciesError` (deps-first invariant)
* `EXTERNAL_UNRESOLVABLE` — no local source found → websearch lane or fail-fast

The indexing pipeline **already** calls the LLM during summarization (stage 4), via `_process_item_inner` → `self._gateway.chat_json(SUMMARY_SYSTEM, SUMMARY_PROMPT)`. A deferred ledger already exists for retrying failed items (LLM errors, embedding errors, cascade failures).

This proposal extends the summarization call so the LLM **self-reports** which external APIs it does not know. Those symbols are **deferred** (not failed, not skipped) and retried on subsequent runs. The import gate contract is unchanged.

## Design principle

> Option B: Post-summarization deferral. The import gate runs exactly as today. If an import root is `EXTERNAL_UNRESOLVABLE`, it still goes to the websearch lane or fail-fast policy. The novelty is that during summarization, the LLM can tell us "I don't know this external API", and we defer that symbol instead of hard-failing or producing a hollow summary.

## What changes

### 1. Prompt schema extension (`src/ai_librarian/llm/prompts.py`)

Add an `unknown_apis` field to the SUMMARY response schema. The LLM lists external API references it cannot reliably summarize.

**New response shape:**

```json
{
  "symbols": [
    {
      "symbol_id": "the member id given above",
      "summary": "concise behavioral summary, <= {summary_budget} characters",
      "parameters_desc": {"param_name": "semantic meaning"},
      "returns_desc": "description of return value or side effects",
      "unknown_apis": ["external.func_a", "external.ClassB.method"]
    }
  ]
}
```

The `unknown_apis` field is optional (may be absent or empty `[]`). When present and non-empty, those API names are recorded as the reason for deferral.

**Prompt instruction addition:** tell the LLM to inspect the source context (which already includes imports/includes/module bindings) and list any external API calls it does not have reliable knowledge of.

### 2. Response parsing (`src/ai_librarian/indexer/pipeline.py`)

In `_process_item_inner`, after parsing the LLM's JSON response:

* If `unknown_apis` is empty or absent → proceed normally (persist summary as today).
* If `unknown_apis` is non-empty → defer the item with reason `"unknown_api"` and store the list of unknown APIs in the deferred ledger entry. Do **not** persist a summary for this item this run.

### 3. Deferral ledger integration

The deferred ledger (`self._deferred`) already supports arbitrary reason strings (`"llm"`, `"embed"`, `"cascade:..."`). Add `"unknown_api"` as a new reason. The entry stores:

```python
{
  "reason": "unknown_api",
  "attempts": N,
  "last_error": None,
  "unknown_apis": ["external.func_a", ...]
}
```

Repair rounds retry deferred items (existing loop). Cascade deferral blocks consumers of deferred items (already implemented).

### 4. Import gate — no change (`_gate_stage`)

The gate runs exactly as today:

* `INTERNAL` / `KNOWN` → skip
* `EXTERNAL` (resolvable, not yet indexed) → `MissingDependenciesError` (deps-first)
* `EXTERNAL_UNRESOLVABLE` → websearch lane or fail-fast per policy

No new LLM call at gate time. The LLM assessment happens later, during summarization.

### 5. Stats and observability

* `stats["llm_calls"]` — already counts chat_json calls; unchanged.
* `stats["deferred_symbols"]` — already counts deferred symbols; now includes `unknown_api` deferrals.
* Optional: add a per-reason breakdown to the deferred ledger for reporting (e.g., how many deferred because of `unknown_api` vs `llm` error).

## What stays the same

| Component | Status |
|-----------|--------|
| Import gate classification logic | Unchanged |
| Websearch lane for EXTERNAL_UNRESOLVABLE | Unchanged |
| Deps-first invariant (MissingDependenciesError) | Unchanged |
| Deferred ledger, repair rounds, cascade deferral | Unchanged mechanism, new reason string |
| Gateway injection into IndexPipeline | Already present (`self._gateway`) |
| Summarization prompt (SUMMARY_SYSTEM / SUMMARY_PROMPT) | Extended with `unknown_apis` field |
| Persisted SymbolMetadata for successfully summarized items | Unchanged |
| Structural row for deferred items (symbol_id, signature, location) | Persisted; summary left empty until resolved |

## What a deferred "unknown_api" symbol looks like

* A structural row exists in the store (symbol_id, qualified name, signature, source coordinate, package).
* `summary` is empty / not yet computed.
* The symbol is in the deferred ledger with reason `"unknown_api"` and the list of APIs the LLM doesn't know.
* Any consumer symbol that depends on it is cascade-deferred.
* On the next run, the repair loop retries it. If the LLM now knows the API (or the dependency package has been indexed and its summary is available), summarization succeeds.

## Implementation steps

### Step 1 — Extend the prompt schema

File: `src/ai_librarian/llm/prompts.py`

* Modify `SUMMARY_PROMPT` to instruct the LLM to populate `unknown_apis` with external API references it cannot reliably summarize.
* Update the JSON schema example to include `"unknown_apis": [...]`.

### Step 2 — Parse `unknown_apis` in `_process_item_inner`

File: `src/ai_librarian/indexer/pipeline.py`

* After `raw = self._gateway.chat_json(...)`, extract `unknown_apis` from the parsed response.
* If non-empty, call `self._deferred_mark(members, "unknown_api", error=None)` and store the `unknown_apis` list. Do not persist the summary.
* If empty, proceed as today.

### Step 3 — Extend deferred ledger entry schema

File: `src/ai_librarian/indexer/pipeline.py`

* The deferred entry dict already supports arbitrary keys. Add `unknown_apis` field alongside `reason`, `attempts`, `last_error`.
* Ensure `_persist_deferred` and `_rehydrate_deferred` handle the new field (they operate on the dict generically, so likely no change needed).

### Step 4 — Add tests

File: `tests/python/test_indexer_pipeline.py` (or new test file)

* Test that an LLM response with `unknown_apis: ["some.external.func"]` defers the symbol with reason `"unknown_api"`.
* Test that a symbol deferred with `unknown_api` is retried on subsequent runs.
* Test that cascade deferral blocks consumers of an `unknown_api`-deferred symbol.

### Step 5 — Documentation

* Update `src/ai_librarian/parsing/registry.py` docstring if needed to note that `KNOWN` classification can also come from LLM self-assessment at summarization time (not gate time).
* Add a note in `docs/` about the `unknown_api` deferral reason.

## Complexity assessment

| Aspect | Effort | Risk |
|--------|--------|------|
| Prompt schema extension | Low | Low — schema is additive |
| Response parsing + deferral | Low | Medium — must not break existing deferral flow |
| Deferred ledger changes | Low | Low — already generic dict |
| Import gate changes | None | None |
| Tests | Medium | Low |

**Estimated:** 1–2 days of focused work.

## Open questions

1. **Retry trigger:** Should `unknown_api` deferrals be retried every run, or only when a dependency package is newly indexed? The repair loop retries all deferred items each run, which is simple but may waste LLM calls on permanently unknown APIs.
2. **Threshold:** Does a single `unknown_api` defer the whole symbol/item, or just that API reference within the summary? Proposal: defer the whole item (simpler, matches existing deferral granularity).
3. **LLM visibility:** The LLM already sees imports in `source_context`. Confirm this is sufficient for it to identify which external APIs it doesn't know. If not, we may need to pass a dedicated `external_imports` block.

## Files to touch

1. `src/ai_librarian/llm/prompts.py` — SUMMARY_PROMPT schema extension
2. `src/ai_librarian/indexer/pipeline.py` — response parsing, deferral marking
3. `tests/python/test_indexer_pipeline.py` — new tests for unknown_api deferral
4. `docs/ASK_LLM_FOR_KNOWN.md` — this document
