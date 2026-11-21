# Benchmark 2026-11-15: retrieval, chat, images, tagging operations

Evaluation database: `eventlens-bench-eval` (pgvector, volume
`eventlens-bench-eval-pg`, database `rag_eval`). It holds 400 current
articles: v1 `search-test-200-v1` and v2 `search-test-200-v2`.

Every label used below is a **machine candidate**. The v1 questions are
earlier agent drafts. The v2 questions were drafted by gpt-4o from the article
text. No human has reviewed them, so these numbers compare configurations
only. They are not gold quality.

## 1. Measured

### Full reindex with OpenAI embeddings

| | |
| --- | --- |
| Articles / chunks | 400 / 1,896 (`codepoint-1200-200.v1`) |
| Requests | 400 (one per article, up to 64 inputs each) |
| Reported tokens | 1,012,828 |
| Cost | 20,256,560 nano-USD ≈ **$0.0203** (list price $0.02 per 1M) |
| Wall / peak RSS | 224 s / 149 MB |
| Identity | `text-embedding-3-small` / 1536 / `eventlens-news.openai.v1` |

### Retrieval: lexical vs semantic vs hybrid (same corpus, chunks, questions)

The questions are frozen in `.private/retrieval-bench-20261115/questions.json`
and `split-lock.json` (sha256 of the file and of the test IDs). There are 150
questions: v1 dev 38 / test 58, v2 dev 22 / test 32. One v2 draft was dropped
because its quote was not found verbatim.

Configuration was chosen on dev only. On dev, the hybrid profiles
`sel3`/`div3`/`div2` gave the same ranking as `baseline`, with lower evidence
coverage (0.765 vs 0.850), so `baseline` was kept. The test split was then run
once.

How the metrics are computed:

- Recall@k, MRR and nDCG@10 use the fused article ranking (depth 10).
- Span coverage counts the gold passages that appear in the evidence actually
  delivered after the context budget.
- The deployed byte-bound budget delivers only 3 articles per question.

Test results (answerable = 79):

| Mode | Recall@5 | Recall@10 | MRR | nDCG@10 | Span coverage | p50 / p95 ms | Query embedding |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| PostgreSQL lexical | 0.848 | 0.851 | 0.810 | 0.813 | 0.750 | 286 / 325 | none |
| Semantic (OpenAI) | **0.984** | **0.994** | **0.936** | **0.943** | **0.918** | 458 / 725 | 90 requests, 4,683 tokens, ≈ $0.0001 |
| Hybrid (RRF 1:1) | 0.903 | 0.956 | 0.886 | 0.894 | 0.825 | 775 / 1014 | same as semantic |

Same table split by corpus:

| Corpus | Lexical nDCG@10 | Semantic nDCG@10 | Hybrid nDCG@10 |
| --- | ---: | ---: | ---: |
| v1 (n=53) | 0.828 | 0.934 | 0.904 |
| v2 (n=26) | 0.784 | 0.962 | 0.874 |

- **No-answer questions (11).** Retrieval never returns an empty result: it
  always delivers 3 articles. Unanswerable questions have to be handled by
  the chat model (see below).
- **Bias warning.** The v2 questions were written by gpt-4o from the same
  articles, and an OpenAI model embeds them. That may favour semantic search
  on v2. Human-written questions are needed before choosing production.
- **Resources.** Peak RSS of the benchmark process was 141 MB. Latency
  includes the query embedding round-trip.

### gpt-4o chat on real evidence

The run used the hybrid baseline and the live policy on 15 answerable and 11
no-answer test questions.

| | |
| --- | --- |
| Answerable | 12 answered, 3 abstained, 0 failed; **12 of 12 answers cite the candidate gold article** |
| No-answer | **10 of 11 abstained**, 1 answered (needs human review: the corpus may answer it, or it is a hallucination) |
| Citations | 25 of 25 are exact NFC slices of the current revision |
| Latency | p50 2.25 s, max 4.1 s |
| Tokens / cost | 66,011 in / 3,343 out ≈ **$0.198** for 26 runs (≈ $0.0076 per question) |

### Lead images in a real browser

Chromium 156 against rag-api + crud-api + web on the eval database, all 400
articles loaded:

| Run | Loaded | Fallback | Problem |
| --- | ---: | ---: | --- |
| 1 | 200 / 200 | 0 | none |
| 2 | 199 / 200 | 1 | `ichef.bbci.co.uk` `net::ERR_CONNECTION_RESET` (intermittent; curl returns 200 for all 6 BBC images) |

- Frames keep a 4:3 ratio, so the layout does not shift.
- The article-page hero image loads with `referrerpolicy=no-referrer` and a
  credit line.
- `premedia.vneconomy.vn` loads normally in the browser. The earlier
  certificate error came from the sandbox proxy.

### Tagging operations (containerized worker, no OpenAI)

The worker image `eventlens-rag-worker-tagging:local` is 1.91 GB with
CPU-only torch. It mounts the `eventlens-topic-models` volume read-only. Its
SHA256SUMS were verified after the copy, and the artifact and encoder sha256
are verified again on load.

| Check | Result |
| --- | --- |
| Import v1 → tagged without being asked | 200 in 28.8 s (includes model load) |
| Import v2 | 400 in another 17.4 s |
| Labels with default config | 0 (the silver artifact is untrusted) |
| Update imported while the worker was down → restart | the 1 pending revision was tagged 5.2 s after restart; 401 results in total |
| Repeat import | 0 new results |
| Trusting a non-production artifact without `TRUST_SCOPE=eval` | worker refuses to start |
| Trust with scope `eval` | 464 labels within 14.3 s |
| Live update while the worker runs | tagged in 2.0 s; the new revision has a classification and a label |
| API | taxonomy v2 / 19 topics; filter subset correct; detail shows provenance and model version |

## 2. Smoke only (not quality)

- Tag distribution and abstain counts of the E5 and fastText artifacts. Both
  were trained on silver-v1 agent labels.
- Title-as-query vector sanity checks (an earlier run).

## 3. Waiting for humans

| What | File | Then run |
| --- | --- | --- |
| Retrieval qrels review (150 questions, 178 rows; 108 test rows) | `.private/retrieval-bench-20261115/review-sheet-v1.csv` (`decision` = accept / edit / reject, `reviewer`) | `retrieval_bench.py apply-review <dir> v1 [DB_URL]`, then run with `--reviewed v1` |
| 19-tag gold: annotators A and B (235 articles, order in `worklist-ids-v1.txt`) | `.private/topic-model-benchmark-20261114/review/annotator-{a,b}.csv` | `./run_gold_bench.sh v1`. It stops at the first human step and today reports "annotator sheets incomplete". Then agreement → adjudication → finalize → freeze split → E5 / fastText × 4 input strategies |
| Production choice of retrieval mode, tag model and thresholds | — | only after the two reviews above |

## 4. Reproduce

The retrieval review sheet has one row per relevant article, so 18 questions
have multiple rows. Review each row separately. `reject` removes only that
article from the qrels; rejecting every row removes the question. For a
no-answer question, reject its single empty-article row to remove it. An
`edit` decision needs an `edited_question`, `edited_quote` or `edited_grade`; an edited quote
must occur exactly once in the current article revision. Pass the evaluation
DB URL to `apply-review` when any quote is edited. All 108 test rows must have
a decision and reviewer. Undecided dev questions are omitted from the reviewed
set. Review dev rows as well before using reviewed dev results to tune a
configuration. The review output records hashes of the locked source questions
and review sheet. The original machine-candidate benchmark remains separate.

The `grade` column shows the candidate relevance grade (`2` = direct answer,
`1` = partial relevance). If a reviewer changes it, use `decision=edit` and
fill `edited_grade` with `1` or `2`. The 2026-11-15 sheet was upgraded to show
these columns while every decision was still blank; the prior bytes are backed
up under `.private/agent-review-20261115/review-sheet-before-grade.csv`.

An independent agent review is stored in `.private/agent-review-20261115/`.
It is **silver, not human gold**: 235 topic proposals and 178 qrel decisions,
with uncertainty queues. It has not been copied into the human review fields,
used for production trust, or used to report gold F1.

```sh
# tagging ops (no OpenAI)
sh scripts/rag/tagging-ops-e2e.sh <v1-dir> <v2-dir> <artifact-dir>
# full reindex on the eval DB (OpenAI embeddings)
EVENTLENS_RAG_EMBEDDING_PROVIDER=live ... eventlens-rag rebuild
# retrieval (after human review; source data and reviewed data stay separate)
python scripts/rag/retrieval_bench.py apply-review .private/retrieval-bench-20261115 v1
# If any edited_quote is filled, append the evaluation DB_URL to apply-review.
python scripts/rag/retrieval_bench.py run DB_URL .private/retrieval-bench-20261115 test --reviewed v1
# chat
python scripts/rag/chat_eval.py <db> .private/retrieval-bench-20261115 <out> 15
# images
sh scripts/news/cdn-image-check.sh <db>
```

Reports: `.omo/evidence/{tagging-ops-e2e,retrieval-bench-20261115,cdn-image-check}/`
and `.private/retrieval-bench-20261115/run-{dev,test}-*.json`. Dev runs
superseded by a harness fix are kept with the prefix `superseded-`.

OpenAI spend for this stage: reindex $0.020, gpt-4o question drafts $0.193,
chat evaluation $0.198, query embeddings < $0.001. Total about **$0.41**.
