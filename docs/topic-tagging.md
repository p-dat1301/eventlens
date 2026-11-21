# Topic tagging (19-tag taxonomy, CPU classifier)

Tagging runs on the CPU and calls no external API. **No model is production**
yet. E5-small + logistic regression is the *candidate* and fastText is the
*baseline*. Both artifacts were trained on agent labels (silver-v1), so every
number below is a technical smoke figure, not accuracy.

## 1. Taxonomy `topic-taxonomy.v2`

The taxonomy has 19 codes, listed in the order of the labeling guide:
politics, economy, business, finance, technology, public_safety, law,
transportation, health, environment, energy, weather, sports, culture,
entertainment, education, travel, real_estate, other.

Where each part is defined:

| Part | Location |
| --- | --- |
| Contract | `backend.shared.contracts.taxonomy` (`TopicTag`, `TOPIC_TAGS`) |
| Database | `rag_topics`, migration `rag_0007_topic_classifier`; codes added, none renamed, so existing labels keep their meaning |
| API | `/topics`, facets and the `topic_ids` filter read from the database |
| Web | the filters load the topic list from the API |

`other` means that no specific tag fits. It is **never** used for an
abstention: an abstained revision has no tag and is counted in
`topics_unclassified`.

## 2. Classifier result and decision

The worker command is `eventlens-rag-worker tag [--max-articles N] [--batch B]`.
It needs the optional dependency group (`uv sync --group tagging`).

- **Artifact.** `EVENTLENS_RAG_TOPIC_CLASSIFIER_DIR` names an artifact in the
  `topic-classifier-artifact.v1` format: `manifest.json` plus files listed by
  sha256. E5 artifacts ship `head.json` (per-tag coef/intercept, no pickle);
  fastText artifacts ship `model.bin`.
- **Encoder.** The E5 encoder loads offline from
  `EVENTLENS_RAG_TOPIC_ENCODER_DIR`, or from the path in the manifest. Its
  `model.safetensors` must match the pinned sha256.
- **Identity.** `model_version` is `<classifier_id>@<sha256(manifest)[:16]>`.
  `input_version` is the input rule, for example `head1000.clean-nfc.v1`:
  the title and the content (HTML entities unescaped, NFC, whitespace
  collapsed), cut to the first 1000 characters, exactly as in the benchmark.
  `decision_version` is the version of the per-tag thresholds.
- **Stored result.** Each revision gets one immutable row in
  `rag_topic_classifications` with the score of all 19 tags, the decided tags,
  and `status`: `labeled` or `abstained` (reason `below_threshold` or
  `empty_input`).
- **Decision rule.** Specific tags that pass their threshold are kept, best
  score first, up to 3. If none pass, `other` is used only when its own score
  passes its threshold *and* it ranks first. Otherwise the revision abstains.
- **Labels.** Labels are written only for model versions listed in
  `EVENTLENS_RAG_TRUSTED_TOPIC_CLASSIFIERS`. That list is empty by default, so
  a candidate stores scores but publishes nothing. A sync makes the
  classifier labels of each current revision exactly that identity's tags
  (provenance `classifier`, `match_method` `topic_classifier`, with
  `model_version` and per-tag `confidence`). Trusting another version
  replaces the old labels.
- **Re-runs.** A repeat run scores nothing. An updated article is a new
  revision, so it is classified on its own and the old revision's labels
  leave the current view.

## 3. Smoke results on real data

Run: `sh scripts/rag/tagging-e2e.sh <v1-dir> <v2-dir> <e5-artifact> <ft-artifact>`.
The report is written to `.omo/evidence/tagging-e2e/<run>/report.json`.

Run `20261115T102132Z` on 400 articles (200 from v1, 200 from v2):

| Step | Result |
| --- | --- |
| Import v1 + v2 / repeat | 400 revisions / 0 new |
| fastText baseline, untrusted | 400 classified (271 labeled, 129 abstained), **0 labels published**; 0.39 s scoring, about 140 MB peak RSS |
| E5 candidate, trusted *in this eval DB only* | 400 classified (325 labeled, 75 abstained), 464 labels; 6.7 s scoring (≈ 17 ms/article on CPU), 12.3 s including model load, about 1.18 GB peak RSS |
| Repeat tag / tag after repeat import | 0 scored, 0 recorded |
| Update 1 article | 1 scored, 2 labels for the new revision, 0 current labels on the old revision |
| API | taxonomy v2 with 19 topics; 17 topics have articles; 75 unclassified; filter `economy`: all 50 items on the first page carry the tag; detail label `classifier` / `topic_classifier` / matching model version / confidence present |
| `other` decided | E5: 1, fastText: 6 (abstentions are not counted as `other`) |

E5 decided 0 `weather` and 0 `environment` articles out of 400. With only 3
and 7 silver examples, thresholds for 11 of the 19 tags fell back to 0.5. This
is a training-data limit, which is why the gold workflow adds rare-tag
articles.

## 4. Quality: waiting for gold (not measured)

These numbers stay empty until two humans label and an adjudication is
finalized: micro/macro/per-tag F1, exact-set accuracy, abstain rate on gold,
calibration (ECE), and the choice of model and threshold for production.

Workflow (`.private/topic-model-benchmark-20261114/`, see
`review/HUONG-DAN-RA-SOAT.md`):

1. Annotator A fills `annotator-a.csv` and annotator B fills
   `annotator-b.csv`. B works blind. Follow the order in
   `review/worklist-ids-v1.txt`: the 86 rows of the silver review queue,
   then 35 rare-tag supplement articles from v2 (chosen by model score plus
   keywords; labels left empty), then 27 pilot articles with a rare silver
   tag, then the remaining 87.
2. `annotation.py agreement` computes kappa, then the adjudication is
   resolved, then `annotation.py finalize v1` writes the immutable gold.
3. `split.py freeze v1 v1` creates the split by near-duplicate group, stratified
   by the rarest tag. The split is immutable, and `extend` never changes the
   test set.
4. Run `bench_quality.py eventlens-gold --split v1 --input <strategy>` for
   E5 (truncate / chunk_mean) and fastText.
5. Export a gold-trained artifact with `export_artifact.py`. Only then can it
   be listed in `EVENTLENS_RAG_TRUSTED_TOPIC_CLASSIFIERS` for production.

`e2e_synthetic.sh` runs the whole chain on a scratch copy with synthetic
labels (passed 2026-11-15). Any metric it prints is meaningless.

## 5. Operations (Docker, automatic tagging)

- **Image.** `docker/rag-worker-tagging.Dockerfile` installs the `tagging`
  group. g++ is used only in the build stage, and Linux gets CPU-only torch
  from the `pytorch-cpu` index (1.91 GB image instead of 9.6 GB). Weights are
  never baked into the image.
- **Volume.** `scripts/rag/topic-models-volume.sh <artifact>` copies the
  artifact and the pinned E5 files into the `eventlens-topic-models` volume.
  HF cache symlinks are dereferenced, and sha256 is checked on the host and
  inside the volume. The worker checks the digests again when it loads.
- **Automatic tagging.** `serve` starts a tagging pool when
  `EVENTLENS_RAG_TOPIC_CLASSIFIER_DIR` is set (`--tag-seconds`,
  `--tag-batch`). A revision without a result for the artifact identity is
  picked up on the next poll. That covers new imports and updated articles,
  which are new revisions. A restart resumes from the database.
- **Trust.** A trusted model version whose manifest says `production: false`
  (for example silver-trained) is refused unless
  `EVENTLENS_RAG_TOPIC_TRUST_SCOPE=eval`, which is for evaluation databases
  only. Default: nothing is trusted.
- **Compose files.** Overlays are `docker/news-tagging.compose.yaml` (demo)
  and `docker/tagging-eval.compose.yaml` (`scripts/rag/tagging-ops-e2e.sh`).
  Measured results: `docs/benchmark-20261115.md`.

## 6. Limits

- macOS uses torch 2.14.1 (PyPI) and the Linux image uses 2.15.0+cpu, so
  scores can differ in the last decimals. The tagging ops E2E ran in the
  Linux image.
- A silver label set for the 200 v2 articles was not created. The 35 rare-tag
  articles are queued for human labeling instead.
