# OpenAI live mode (gpt-4o + text-embedding-3-small)

Live mode lets the worker answer chat questions with **gpt-4o**, write optional
summaries with the same model, and embed chunks and queries with
**text-embedding-3-small** (1536 dimensions). Fixture mode stays the default.
Fake models are only used when fixture mode is chosen on purpose.

## 1. Trust and policy

| Artifact | Role |
| --- | --- |
| `src/backend/rag/application/policies/provider-activation.live.openai.v1.json` | Endpoint `https://api.openai.com:443/v1` only; chat `gpt-4o`, which must report snapshot `gpt-4o-2024-08-06`; embeddings `text-embedding-3-small`/1536; transport TLS on, no proxy, no redirect, 0 retries; 5 allowed source field groups. |
| `src/backend/rag/application/policies/synthesis-policy.live.v1.json` | Hard caps (20 articles, 12,000 input "tokens", 1,000 output reserved, 1 call, 0 retries), deadline 45 s / call 40 s, concurrency 4, **cost basis `approved_live`** (gpt-4o $2.50 / $10.00 per 1M tokens, embeddings $0.02 per 1M, list prices as of 2026-11-15, in nano-USD; cap $0.04 per request). |
| `LIVE_POLICY_PIN` in `src/backend/rag/live.py` | The trust registry. It pins the issuer, the policy ID and the **sha256 of the exact policy file**. The policy file cannot approve itself: if you edit it, live mode is refused (`untrusted_issuer`) until a reviewer updates the pin. The test `test_live_policies_bind_real_prices_and_the_pinned_digest` fails until the pin is updated. |

Activation (`evaluate_activation`) runs every check before any request is
sent. Its order: pin → budget binding → transport → corpus/fields → model IDs →
tokenizer → endpoint → key → cost basis. If a check fails, the run gets
`model_unavailable` with the refusal reason, and no fake answer is used.

**Tokenizer.** The tokenizer is `utf8-bytes-upper-bound` v1: the number of
UTF-8 bytes. This is a strict upper bound for byte-level BPE (every token
covers at least one byte), so the budget can never under-count. The ledger
charges `max(local count, reported)`. Measured gap on Vietnamese news: about
11,500 counted vs about 2,500 real input tokens, so the charge is about 3.5×
the list price, and the real evidence budget is about 2,500 tokens. The real
cost is `provider_*_tokens` in the run's `usage`.

**Prompt.** `synthesis-prompt.v2` adds explicit `temporal_claim` rules. Fixture
mode now loads `synthesis-policy.v2` / `provider-activation.fixture.v2`;
`synthesis-policy.v1.json` stays byte-identical (frozen) for the reports that
cite it. `rag-eval` reports now record `synthesis_prompt_version` and
`synthesis_policy_sha256`, because a policy ID alone does not identify a
configuration. Measured on the fixture eval: only token/cost counts moved
(lexical input counted 16,282 → 17,254; hybrid 18,016 → 19,096); no quality
metric changed. Older reports (`synthesis-policy.v1`) are a different
configuration and must not be pooled with new ones.
gpt-4o used to fill `timezone_basis` for absolute dates, which the
`synthesis_draft.v1` contract rejects (`invalid_grounded_answer` /
`schema_violation`; 2 of 3 live runs before the fix, 0 of 3 after).

## 2. Key and environment names

The key never goes into an environment variable, an image or a log.
`EVENTLENS_OPENAI_API_KEY_FILE` points to either:

- a raw key file (Docker secret), or
- a dotenv file such as `.private/openai.env`. The key is read from
  `EVENTLENS_OPENAI_API_KEY`, `OPENAI_API_KEY` or
  `EVENTLENS_RAG_SUMMARY_API_KEY`. A reference like `$OPENAI_API_KEY` is
  resolved. If the values disagree, it fails with `conflicting_keys`.

**Do not `source .private/openai.env`.** Live activation rejects every
`OPENAI_*` variable in the environment as an unapproved override
(`endpoint_invalid`), and it also rejects a proxy or TLS override
(`proxy_not_allowed`, `tls_verification_disabled`). Setting both
`EVENTLENS_OPENAI_API_KEY` and `..._FILE` is ambiguous and is refused.

```sh
export EVENTLENS_OPENAI_API_KEY_FILE=$PWD/.private/openai.env
export EVENTLENS_OPENAI_BASE_URL=https://api.openai.com/v1
export EVENTLENS_CHAT_MODEL=gpt-4o
export EVENTLENS_EMBEDDING_MODEL=text-embedding-3-small
export EVENTLENS_RAG_ANSWER_PROVIDER=live      # chat (worker runs/serve)
export EVENTLENS_RAG_EMBEDDING_PROVIDER=live   # rebuild / enrich vectors
# optional, separate work, OFF by default (a summary job exists for every revision):
# export EVENTLENS_RAG_SUMMARY_PROVIDER=live
.venv/bin/eventlens-rag live-check            # activation + 1 tiny embedding; never prints the key
```

## 3. Reindex, updates, deletes

`eventlens-rag rebuild` embeds with the provider chosen by
`EVENTLENS_RAG_EMBEDDING_PROVIDER` and switches the active generations in one
transaction. It prints a JSON line with the model, version, corpus generation,
staged/reused counts, requests, reported tokens and cost.

- **Identity.** The identity is `text-embedding-3-small` / `text-embedding-3-small`
  / 1536 / chunker `codepoint-1200-200.v1` / `nfc.v1` /
  `eventlens-news.openai.v1`. Queries use the same identity. Retrieval only
  reads vectors whose generation matches it, so after a model switch, fake or
  old vectors are never mixed in.
- **Model or chunker change.** A new identity means a full re-embed on the next
  `rebuild`. A repeat `rebuild` reuses everything and sends 0 requests.
- **Updated article.** A new revision is embedded once. The old revision's
  vectors are no longer current.
- **Tombstoned article.** It drops out of the current generations.
  `rebuild` does not re-embed it.

## 4. Docker

`scripts/news/demo.sh mode live` adds `docker/news-live.compose.yaml`:

- **Key mounting.** Only `rag-worker` and `tools` get the key, as the Compose
  secret `/run/secrets/openai_api_key` (default source `.private/openai.env`,
  override with `NEWS_DEMO_OPENAI_KEY_FILE`).
- **rag-api.** It only learns that answers are enabled; it never gets the key.
- **Image.** `.private` and `.env*` are excluded by `.dockerignore`.
- **Indexing.** Then run `scripts/news/demo.sh reindex` (or `import`) so the
  chunks carry live vectors.

## 5. End-to-end check

```sh
sh scripts/rag/live-e2e.sh <v1-dir> <v2-dir> 15
```

The script owns a throwaway pgvector `rag_eval` database and imports 15 v1 and
15 v2 records. It then checks: fixture rebuild → live reindex → repeat (0
requests) → repeat import → update → title-query sanity → 3 answerable and 1
unanswerable gpt-4o runs with exact-slice citation checks → scripted provider
failures → a key leak scan. The report goes to
`.omo/evidence/live-e2e/<run>/report.json` and holds only IDs, counts, codes
and timings.

### Measured (2026-11-15, run `20261115T093522Z`, 30 articles)

| Step | Result |
| --- | --- |
| Import v1 15 / v2 15 | 15 + 15 revisions, 15 images (v2); repeat import: 0 rows |
| Fixture → live reindex | 30 articles, 141 chunks, 30 requests, 74,535 reported tokens, 1,490,700 nano-USD (≈ $0.0015), 17.7 s |
| Repeat rebuild / after repeat import | 30 reused, 0 requests |
| Update 1 article | 1 new revision, 1 request (4 chunks, 2,074 tokens), 0 current vectors of the old revision |
| Active identity | before: fixture-embedding ×30; after: text-embedding-3-small ×30 |
| Title-as-query sanity (8) | top-1 8/8 (sanity only, not a benchmark) |
| gpt-4o answerable (3) | 3/3 answered; citations 3, 6, 1, all exact NFC slices of the current revision; 2.4–5.0 s; real tokens about 2.5k in / 150–630 out ≈ $0.008–0.013 per run |
| Unanswerable (1) | abstained, 0 citations, 1.6 s |
| Provider 500 / 429 / timeout / bad JSON | `model_unavailable` + `provider_unavailable` / `provider_rate_limited` / `provider_timeout` / `provider_invalid_json`; the query embedding fails first (lexical fallback), then 1 chat call; 0 retries |
| Key leak scan | 0 run/message rows, 0 in report |

### Limits

- The latency numbers come from 4 runs, which is not enough for p50/p95.
  Retrieval quality is not measured here (that needs human-reviewed qrels;
  stage 4).
- Answers are not checked against human labels. Here "grounded" only means
  that every citation is an exact slice of the current revision.
- This pilot embedded 30 articles. See the [full 400-article reindex and retrieval
  benchmark](benchmark-20261115.md) for the later run.
- The Elasticsearch semantic path (`EVENTLENS_RAG_SEARCH_EMBEDDINGS`) is not
  wired to OpenAI. The live path is PostgreSQL pgvector plus lexical retrieval.
