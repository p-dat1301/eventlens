# Cơ sở dữ liệu RAG: bảng và trường

EventLens dùng **một database PostgreSQL 17 có extension pgvector**. Database này có 30 bảng và 3 view, tất cả mang tiền tố `rag_`. Chỉ module `backend.rag` định nghĩa bảng, các phần còn lại của repo không có bảng riêng.

Tài liệu này mô tả schema ở revision Alembic `rag_0007_topic_classifier`. Cột "Số dòng mẫu" lấy từ DB demo `eventlens_news_eval` ngày 2026-11-29.

## Mục lục

- [1. Tạo bảng và migration](#1-tạo-bảng-và-migration)
- [2. Luồng dữ liệu](#2-luồng-dữ-liệu)
- [3. Quy ước chung](#3-quy-ước-chung)
- [A. Nhận bài (handoff import)](#a-nhận-bài-handoff-import)
- [B. Chunk và embedding](#b-chunk-và-embedding)
- [C. Search projection](#c-search-projection)
- [D. Enrichment, chủ đề và địa danh](#d-enrichment-chủ-đề-và-địa-danh)
- [E. Tóm tắt bài](#e-tóm-tắt-bài)
- [F. Chat hỏi đáp có trích dẫn](#f-chat-hỏi-đáp-có-trích-dẫn)
- [G. Hàng đợi job và quản lý migration](#g-hàng-đợi-job-và-quản-lý-migration)
- [Phụ lục: quan hệ khóa ngoại](#phụ-lục-quan-hệ-khóa-ngoại)

## 1. Tạo bảng và migration

Không ai tạo bảng bằng tay. Alembic là nguồn duy nhất định nghĩa schema.

| Revision | File | Nội dung chính |
| --- | --- | --- |
| `rag_0001_baseline` | `src/backend/rag/infra/postgres/revisions/versions/rag_0001_baseline.py` | Schema giống hệt bộ SQL cũ 001–007: `rag_article_documents`, `rag_article_current`, `rag_index_generations`, `rag_chunks`, `rag_enrichment_jobs`, `rag_enrichment_versions`, `rag_enrichment_publications`, `rag_source_references`, `rag_schema_migrations` |
| `rag_0002_source_versions` | `…/rag_0002_source_versions.py` | `rag_source_versions` |
| `rag_0003_search_platform` | `…/rag_0003_search_platform.py` | `rag_search_generations`, `rag_search_outbox`, `rag_search_embedding_cache` |
| `rag_0004_news_backend` | `…/rag_0004_news_backend.py` | `rag_topics`, `rag_locations`, `rag_location_aliases`, `rag_article_labels`, `rag_label_syncs`, `rag_article_summaries`, `rag_work_jobs`, `rag_sessions`, `rag_conversations`, `rag_query_runs`, `rag_messages`, `rag_run_citations` |
| `rag_0005_review_remediation` | `…/rag_0005_review_remediation.py` | `rag_conversation_creations`. Thêm `usage_status`, `reported_model`, `model_match` vào `rag_article_summaries` |
| `rag_0006_lead_images` | `…/rag_0006_lead_images.py` | `rag_source_version_images` |
| `rag_0007_topic_classifier` | `…/rag_0007_topic_classifier.py` | `rag_topic_classifications`. Mở rộng `rag_topics` từ 11 lên 19 chủ đề. Thêm nguồn `classifier` vào `rag_article_labels` |

Lệnh chạy migration:

```sh
# Stack demo: `up` đã tự chạy migrate trong container
sh scripts/news/demo.sh up

# Dev không Docker: tạo DB eventlens_rag rồi migrate
make infra rag-db-create rag-migrate

# Gọi thẳng CLI (cần EVENTLENS_RAG_DATABASE_URL)
uv run eventlens-rag migrate
```

`migrate` bật extension `vector` rồi nâng schema lên revision mới nhất. Chạy lại nhiều lần không sao.

Thư mục `src/backend/rag/infra/postgres/migrations/001_…007_*.sql` là bộ migration cũ, có từ trước khi chuyển sang Alembic. Bộ này chỉ còn dùng để chuyển một DB đời cũ sang Alembic, qua `make rag-preflight` (chỉ đọc) và `make rag-adopt`. Lịch sử chi tiết xem `docs/designs/rag-sqlalchemy-alembic-migration.md`.

## 2. Luồng dữ liệu

```mermaid
flowchart LR
    H[Batch handoff<br/>articles.jsonl + manifest] --> A[A. Nhận bài<br/>source_versions, documents, current]
    A --> B[B. Chunk + embedding<br/>index_generations, chunks]
    A --> C[C. Search outbox<br/>→ Elasticsearch]
    B --> C
    A --> D[D. Enrichment + nhãn<br/>topics, locations, labels]
    A --> E[E. Tóm tắt<br/>article_summaries]
    B --> F[F. Chat<br/>conversations, query_runs, citations]
    D --> F
    G[G. rag_work_jobs] -.-> E
    G -.-> F
```

1. `eventlens-rag handoff-import` ghi bài vào nhóm A, rồi đẩy một sự kiện vào outbox (nhóm C).
2. `eventlens-rag rebuild` cắt bài thành chunk và gọi model embedding (nhóm B). Revision nào đã có generation cùng identity thì được dùng lại, không gọi provider lần nữa.
3. Enrichment và classifier gắn nhãn chủ đề và địa danh (nhóm D).
4. Worker lấy job `summary` trong `rag_work_jobs` để viết tóm tắt (nhóm E), và lấy job `query_run` để trả lời chat (nhóm F).

## 3. Quy ước chung

- **Khóa của một revision bài** là cặp `(article_id, content_hash)`. Bài đổi nội dung thì sinh `content_hash` mới, tức một revision mới. Revision cũ vẫn được giữ.
- **`rag_article_current`** trỏ tới revision đang hiển thị của mỗi bài. Hầu hết truy vấn đọc đi qua các view `rag_current_*`, nên tự loại bài đã bị tombstone.
- **Tombstone** (`tombstoned_at` khác NULL) là xóa mềm: bài bị ẩn khỏi tìm kiếm và catalog nhưng dữ liệu vẫn còn.
- **Lease cho job:** `status = PROCESSING` đi kèm `lease_expires_at`. Lease hết hạn thì worker khác được nhận lại job. `claim_generation` tăng lên mỗi lần job bị nhận, để chặn worker cũ ghi đè kết quả.
- **Idempotency:** cột `idempotency_key` cùng `request_sha256` bảo đảm client gửi lại một request thì nhận lại đúng kết quả cũ, không tạo bản ghi trùng.
- **Version:** mọi kết quả từ model (embedding, nhãn, tóm tắt) đều ghi rõ `model_version`, `prompt_version` hoặc `*_version`. Đổi model thì tạo kết quả mới, không ghi đè kết quả cũ.
- **Ký hiệu trong bảng field:** **PK** là khóa chính, **FK** là khóa ngoại, **NN** là bắt buộc (NOT NULL), **UQ** là ràng buộc duy nhất.

---

## A. Nhận bài (handoff import)

Nhóm này nhận batch bài đã crawl và chuẩn hóa, ghi bản thân bài, nguồn gốc của nó và revision đang hiển thị.

### `rag_article_documents`: nội dung bài theo từng revision

Mỗi dòng là một revision của một bài. Đây là bảng gốc, gần như mọi bảng khác đều có FK trỏ về `(article_id, content_hash)` của bảng này. Số dòng mẫu: 400.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `article_id` | uuid | PK, NN | ID ổn định của bài, giữ nguyên qua các revision |
| `content_hash` | text | PK, NN | Hash nội dung đã chuẩn hóa, mỗi revision một hash |
| `source_id` | uuid | NN | ID nguồn báo (vd. VnExpress, Tuổi Trẻ) |
| `title` | text | NN | Tiêu đề bài |
| `normalized_content` | text | NN | Nội dung đã làm sạch. Offset của chunk và trích dẫn đều tính trên chuỗi này |
| `source_published_at` | timestamptz | | Thời điểm báo đăng bài |
| `tombstoned_at` | timestamptz | | Thời điểm revision bị xóa mềm |
| `search_vector` | tsvector | | Chỉ mục full-text của Postgres, phục vụ tìm kiếm từ khóa |
| `created_at` | timestamptz | NN | Thời điểm ghi vào DB |
| `document_json` | jsonb | | Toàn bộ `ArticleDocument`: `raw_content`, `canonical_url`, `source_name`, `source_domain`, `evidence_spans`, `visibility`, `normalization_version`, `content_fingerprint`, `ingested_at`, `processed_at`, `schema_version` |

### `rag_article_current`: revision đang hiển thị

Mỗi bài có đúng một dòng ở đây, trỏ tới revision và generation index đang dùng. Số dòng mẫu: 400.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `article_id` | uuid | PK, NN | ID bài |
| `content_hash` | text | NN, FK → `rag_article_documents` | Revision đang hiển thị |
| `active_index_generation` | bigint | FK → `rag_index_generations.generation` | Generation chunk và vector đang dùng cho tìm kiếm |
| `tombstoned_at` | timestamptz | | Khác NULL nghĩa là bài đã bị ẩn |

### `rag_source_versions`: nguồn gốc của batch handoff

Ghi lại mỗi phiên bản bài đến từ export nào, lúc nào và chất lượng parse ra sao. Bảng này giúp truy vết ngược một revision về batch gốc. Số dòng mẫu: 400, gồm 2 export là `search-test-200-v1` và `search-test-200-v2`.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `article_version_id` | uuid | PK, NN | ID phiên bản bài phía upstream (pipeline crawl) |
| `article_id` | uuid | NN, FK (cùng `content_hash`) | Bài tương ứng |
| `content_hash` | text | NN | Revision tương ứng trong `rag_article_documents` |
| `upstream_content_hash` | text | NN, 64 ký tự hex | Hash nội dung do upstream tính |
| `upstream_normalization_version` | text | NN, không rỗng | Version bộ chuẩn hóa phía upstream |
| `parse_version` | text | NN, không rỗng | Version parser HTML (vd. `parser-v1`, `parser-v2`) |
| `quality_status` | text | NN, `passed` hoặc `warning` | Kết quả kiểm tra chất lượng của upstream |
| `export_id` | text | NN, không rỗng | Batch handoff (vd. `search-test-200-v1`) |
| `fetched_at` | timestamptz | NN | Lúc crawler tải bài |
| `updated_at_source` | timestamptz | | Lúc báo sửa bài, nếu báo có công bố |
| `language` | text | NN | Ngôn ngữ (`vi`) |
| `word_count` | integer | NN, ≥ 0 | Số từ |
| `recorded_at` | timestamptz | NN | Lúc import vào DB |

### `rag_source_version_images`: ảnh đại diện

Có từ handoff v2. Mỗi phiên bản bài có tối đa một ảnh. Web tải ảnh thẳng từ URL này. Số dòng mẫu: 200.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `article_version_id` | uuid | PK, NN, FK → `rag_source_versions` | Phiên bản bài |
| `lead_image_url` | text | NN, chỉ `https://`, tối đa 2048 ký tự | URL ảnh |
| `export_id` | text | NN | Batch chứa ảnh |
| `recorded_at` | timestamptz | NN | Lúc ghi |

### View `rag_current_lexical`

Lấy `rag_article_documents` nối với `rag_article_current`, chỉ giữ revision đang hiển thị và chưa bị tombstone. Tìm kiếm full-text, catalog và lệnh `rebuild` đều đọc từ view này.

---

## B. Chunk và embedding

Nhóm này cắt bài thành đoạn nhỏ (chunk), gắn vector embedding cho từng chunk và quản lý theo "generation". Mỗi generation ứng với một bộ model và chunker.

### `rag_index_generations`: một lần index một revision bài

Mỗi dòng ghi một lần index một revision bài, ứng với một bộ (model embedding, chunker, normalization). Khi đổi model sẽ có generation mới, và chỉ khi generation mới xong hết thì `rag_article_current.active_index_generation` mới chuyển sang nó. Số dòng mẫu: 600, gồm 200 generation `fixture-embedding` cũ và 400 generation `text-embedding-3-small` đang dùng.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `generation` | bigint | PK, NN | ID generation |
| `embedding_model` | text | NN | Model embedding (vd. `text-embedding-3-small`, `fixture-embedding`) |
| `embedding_version` | text | NN | Version hoặc revision của model |
| `embedding_dimension` | integer | NN, **bắt buộc = 1536** | Số chiều vector |
| `chunker_version` | text | NN | Version thuật toán cắt chunk |
| `status` | text | NN | Trạng thái generation. View vector chỉ đọc generation có `ACTIVE` |
| `indexed_at` | timestamptz | NN | Lúc index xong |
| `article_id` | uuid | FK (cùng `content_hash`) | Bài được index |
| `content_hash` | text | | Revision được index |
| `normalization_version` | text | NN | Version chuẩn hóa văn bản lúc index |
| `corpus_generation` | text | NN | Định danh của toàn bộ đợt build corpus |
| `expected_chunks` | integer | NN | Số chunk dự kiến, dùng để kiểm tra generation đã đủ chunk chưa |

### `rag_chunks`: đoạn văn và vector

Mỗi dòng là một đoạn của bài kèm vector embedding. Đây là dữ liệu cho tìm kiếm ngữ nghĩa và cho chatbot lấy ngữ cảnh. Số dòng mẫu: 2.863.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `chunk_id` | uuid | PK, NN | ID chunk |
| `article_id` | uuid | NN, FK (cùng `content_hash`) | Bài |
| `content_hash` | text | NN | Revision |
| `generation` | bigint | NN, FK → `rag_index_generations` | Generation sinh ra chunk |
| `chunk_index` | integer | NN | Thứ tự chunk trong bài, bắt đầu từ 0 |
| `start_offset` | integer | NN, ≥ 0 | Vị trí bắt đầu trong `normalized_content` |
| `end_offset` | integer | NN, > `start_offset` | Vị trí kết thúc (không tính ký tự tại vị trí này) |
| `content` | text | NN | Văn bản của chunk |
| `fingerprint` | text | NN | Hash nội dung chunk, dùng để phát hiện chunk trùng |
| `embedding` | vector(1536) | NN | Vector embedding (pgvector) |

Ràng buộc UQ: `(article_id, content_hash, generation, chunk_index)`.

### View `rag_current_vectors`

Chỉ lấy chunk thuộc generation đang active của bài đang hiển thị, với `status = 'ACTIVE'` và chưa bị tombstone. Tìm kiếm vector đọc từ view này.

---

## C. Search projection

Postgres là nơi lưu dữ liệu gốc. Elasticsearch chỉ là bản chiếu (projection) để tìm kiếm, có thể dựng lại bất cứ lúc nào. Thay đổi được đẩy sang Elasticsearch qua một outbox trong cùng transaction với lúc ghi dữ liệu, nên không bị mất sự kiện. Phần này mặc định tắt, chi tiết xem `docs/search-platform.md` và `docs/search-indexing.md`.

### `rag_search_outbox`: hàng đợi sự kiện sang Elasticsearch

Số dòng mẫu: 400, tất cả `article_revision_created` đang `PENDING` vì demo không chạy Elasticsearch.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `event_id` | bigint | PK, NN | ID sự kiện, tăng dần |
| `event_type` | text | NN | `article_revision_created`, `article_revision_updated`, `article_tombstoned`, `enrichment_published` hoặc `embedding_generation_activated` |
| `article_id` | uuid | | Bài liên quan. Chỉ được NULL khi `event_type = embedding_generation_activated` |
| `content_hash` | text | | Revision liên quan |
| `generation_id` | bigint | FK → `rag_search_generations` | Index đích |
| `status` | text | NN | `PENDING`, `PROCESSING`, `DONE` hoặc `FAILED` |
| `attempts` | integer | NN, ≥ 0 | Số lần đã thử |
| `next_attempt_at` | timestamptz | NN | Lần thử tiếp theo (backoff) |
| `lease_expires_at` | timestamptz | | Hạn lease của worker đang xử lý |
| `claim_token` | uuid | | Token của lần nhận việc, chặn worker cũ ghi đè |
| `last_error` | text | | Lỗi gần nhất |
| `created_at` | timestamptz | NN | Lúc tạo sự kiện |
| `completed_at` | timestamptz | | Lúc xử lý xong |

### `rag_search_generations`: các index Elasticsearch

Mỗi dòng là một index vật lý bên Elasticsearch. Index mới được build song song với index cũ, xong mới chuyển alias sang. Số dòng mẫu: 0.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `generation_id` | bigint | PK, NN | ID |
| `index_name` | text | NN, UQ | Tên index bên Elasticsearch |
| `chunk_version` | text | NN | Version chunker dùng cho index |
| `embedding_identity` | text | | Định danh embedding (model + revision). NULL nghĩa là index chỉ có từ khóa |
| `embedding_model` | text | | Tên model |
| `embedding_dimensions` | integer | > 0, đi cùng `embedding_identity` | Số chiều |
| `embedding_revision` | text | | Revision model |
| `status` | text | NN | `BUILDING`, `ACTIVE`, `RETIRED` hoặc `FAILED` |
| `created_at` | timestamptz | NN | Lúc tạo |
| `activated_at` | timestamptz | | Lúc chuyển sang `ACTIVE` |

### `rag_search_embedding_cache`: cache vector

Lưu vector theo hash của đoạn văn bản, để khi rebuild index không phải gọi lại model embedding. Số dòng mẫu: 0.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `text_hash` | text | PK, NN, dạng `sha256:<64 hex>` | Hash văn bản đã embed |
| `embedding_identity` | text | PK, NN | Model + revision |
| `embedding_dimensions` | integer | NN, > 0 | Số chiều |
| `embedding` | double precision[] | NN, độ dài = `embedding_dimensions` | Vector |
| `created_at` | timestamptz | NN | Lúc ghi |

---

## D. Enrichment, chủ đề và địa danh

Nhóm này gắn cho bài nhãn **chủ đề** (topic) và **địa danh** (location). Nhãn có 3 nguồn: LLM enrichment, classifier chủ đề, và gắn tay.

### `rag_topics`: danh mục chủ đề

Bảng từ điển, có 19 chủ đề: `politics`, `economy`, `business`, `finance`, `technology`, `public_safety`, `law`, `transportation`, `health`, `environment`, `energy`, `weather`, `sports`, `culture`, `entertainment`, `education`, `travel`, `real_estate`, `other`.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `topic_code` | text | PK, NN, chỉ `[a-z_]` | Mã chủ đề |
| `name_vi` | text | NN | Tên tiếng Việt (vd. "Kinh tế") |
| `name_en` | text | NN | Tên tiếng Anh |
| `sort_order` | integer | NN, UQ | Thứ tự hiển thị trên web |
| `taxonomy_version` | text | NN | Version bộ phân loại |

### `rag_locations`: danh bạ địa danh (gazetteer)

Cây địa danh Việt Nam, đi từ quốc gia xuống tỉnh và thành phố. Số dòng mẫu: 64, gồm 1 quốc gia, 6 thành phố trực thuộc trung ương, 28 tỉnh và 29 tỉnh cũ.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `location_id` | text | PK, NN, chỉ `[a-z0-9-]` | Mã địa danh |
| `canonical_name` | text | NN | Tên chuẩn |
| `location_type` | text | NN | `country`, `municipality`, `province` hoặc `former_province` (tỉnh cũ trước sáp nhập) |
| `parent_id` | text | FK → `rag_locations` | Đơn vị cha. Chỉ `country` được NULL |
| `valid_until` | date | | Ngày hết hiệu lực, dùng cho tỉnh đã sáp nhập |
| `gazetteer_version` | text | NN | Version bộ danh bạ |

### `rag_location_aliases`: tên gọi khác của địa danh

Dùng để khớp tên trong văn bản (vd. "TP HCM", "Sài Gòn") về một `location_id`. Số dòng mẫu: 149.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `alias_key` | text | PK, NN, chữ thường không dấu, cách nhau một dấu cách | Khóa đã chuẩn hóa để so khớp |
| `location_id` | text | NN, FK → `rag_locations` | Địa danh đích |
| `alias` | text | NN | Cách viết gốc |

### `rag_enrichment_jobs`: job enrichment bằng LLM

Mỗi dòng là một job gọi LLM trích metadata cho một revision bài. Số dòng mẫu: 0.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `job_id` | uuid | PK, NN | ID job |
| `article_id`, `content_hash` | uuid, text | NN, FK | Revision bài |
| `enrichment_version` | text | NN | Version schema của kết quả enrichment |
| `model_version` | text | NN | Model LLM |
| `prompt_version` | text | NN | Version prompt |
| `status` | text | NN | `PENDING`, `PROCESSING`, `READY`, `FAILED` hoặc `STALE` |
| `claim_generation` | bigint | NN | Tăng mỗi lần worker nhận job |
| `lease_expires_at` | timestamptz | | Hạn lease |
| `attempt_count` | integer | NN, ≥ 0 | Số lần đã thử |
| `next_attempt_at` | timestamptz | NN | Lần thử tiếp theo |
| `failure_code` | text | | Mã lỗi |
| `retry_policy_id` | text | | Chính sách retry |
| `cancel_requested_generation` | bigint | | Có yêu cầu hủy job ở `claim_generation` này |
| `created_at`, `updated_at` | timestamptz | NN | Lúc tạo và lúc cập nhật |

Ràng buộc UQ: `(article_id, content_hash, enrichment_version, model_version, prompt_version)`, nên mỗi tổ hợp chỉ có một job.

### `rag_enrichment_versions`: kết quả mới nhất của job

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `job_id` | uuid | PK, NN, FK → `rag_enrichment_jobs` | Job |
| `generation` | bigint | NN, FK → `rag_index_generations` | Generation index đi kèm |
| `metadata` | jsonb | NN | Metadata LLM trích được |
| `published_at` | timestamptz | NN | Lúc công bố |

### `rag_enrichment_publications`: lịch sử công bố enrichment

Lưu bất biến, mỗi lần công bố thêm một dòng. Nhãn từ enrichment trỏ tới bảng này.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `publication_id` | bigint | PK, NN | ID lần công bố |
| `job_id` | uuid | NN, FK → `rag_enrichment_jobs` | Job |
| `claim_generation` | bigint | NN | Lần nhận job đã công bố. Cặp (`job_id`, `claim_generation`) là UQ |
| `index_generation` | bigint | NN, FK → `rag_index_generations` | Generation index |
| `article_id`, `content_hash` | uuid, text | NN, FK | Revision bài |
| `enrichment_version`, `model_version`, `prompt_version` | text | NN | Version |
| `metadata` | jsonb | NN | Metadata |
| `published_at` | timestamptz | NN | Lúc công bố |

### `rag_topic_classifications`: kết quả classifier chủ đề

Mỗi dòng là một lần classifier (vd. e5 hoặc fastText) chấm một revision bài. Số dòng mẫu: 0.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `classification_id` | bigint | PK, NN | ID |
| `article_id`, `content_hash` | uuid, text | NN, FK | Revision bài |
| `classifier_id` | text | NN, `[a-z0-9._-]`, tối đa 64 ký tự | Tên classifier |
| `model_version` | text | NN, 1–200 ký tự | Version model |
| `input_version` | text | NN | Version cách dựng input (tiêu đề, nội dung…) |
| `decision_version` | text | NN | Version luật chọn nhãn (ngưỡng…) |
| `taxonomy_version` | text | NN | Version bộ chủ đề |
| `status` | text | NN | `labeled` (gắn được nhãn) hoặc `abstained` (từ chối gắn) |
| `topics` | text[] | NN | Danh sách chủ đề được chọn. Rỗng khi `abstained` |
| `scores` | jsonb | NN, object | Điểm của từng chủ đề |
| `abstain_reason` | text | | `below_threshold` hoặc `empty_input`. Chỉ có giá trị khi `abstained` |
| `created_at` | timestamptz | NN | Lúc chấm |

Ràng buộc UQ: `(article_id, content_hash, model_version, input_version, decision_version)`.

### `rag_article_labels`: nhãn của bài

Bảng nhãn hợp nhất từ cả 3 nguồn. Số dòng mẫu: 0.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `label_id` | bigint | PK, NN | ID nhãn |
| `article_id`, `content_hash` | uuid, text | NN, FK | Revision bài |
| `kind` | text | NN | `topic` hoặc `location` |
| `topic_code` | text | FK → `rag_topics` | Bắt buộc khi `kind = topic` |
| `location_id` | text | FK → `rag_locations` | Bắt buộc khi `kind = location` |
| `provenance` | text | NN | Nguồn gốc: `enrichment`, `classifier` hoặc `manual` |
| `match_method` | text | NN | Cách khớp: `enrichment_topic`, `gazetteer_alias`, `topic_classifier` hoặc `manual` |
| `publication_id` | bigint | FK → `rag_enrichment_publications` | Bắt buộc khi `provenance = enrichment` |
| `classification_id` | bigint | FK → `rag_topic_classifications` | Bắt buộc khi `provenance = classifier`. Classifier chỉ gắn nhãn `topic` |
| `model_version` | text | | Model sinh ra nhãn |
| `confidence` | double | trong khoảng 0–1 | Độ tin cậy |
| `evidence_span_ids` | uuid[] | NN | Các đoạn văn làm bằng chứng cho nhãn |
| `review_status` | text | NN | `unreviewed`, `approved` hoặc `rejected` |
| `created_at` | timestamptz | NN | Lúc gắn |

### `rag_label_syncs`: lần đồng bộ nhãn từ enrichment

Mỗi revision có một dòng, ghi lại lần áp metadata enrichment thành nhãn.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `article_id`, `content_hash` | uuid, text | PK, NN, FK | Revision bài |
| `outcome` | text | NN | `applied`, `untrusted_model` (model không được tin) hoặc `invalid_metadata` |
| `publication_id` | bigint | FK → `rag_enrichment_publications` | Lần công bố đã dùng |
| `model_version` | text | | Model |
| `topic_labels` | integer | NN, ≥ 0 | Số nhãn chủ đề đã gắn |
| `location_labels` | integer | NN, ≥ 0 | Số nhãn địa danh đã gắn |
| `unmatched_locations` | integer | NN, ≥ 0 | Số địa danh không khớp được với gazetteer |
| `synced_at` | timestamptz | NN | Lúc đồng bộ |

### View `rag_current_labels`

Nhãn của các bài đang hiển thị. View loại nhãn có `review_status = rejected`, và loại cả nhãn đã bị người duyệt từ chối bằng một nhãn `manual` có trạng thái rejected.

---

## E. Tóm tắt bài

### `rag_article_summaries`: tóm tắt do LLM viết

Mỗi dòng là một bản tóm tắt của một revision bài, ứng với một bộ (model, prompt, schema). Job tạo tóm tắt nằm trong `rag_work_jobs` với `kind = summary`. Số dòng mẫu: 200.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `summary_id` | uuid | PK, NN | ID |
| `article_id`, `content_hash` | uuid, text | NN, FK | Revision bài |
| `job_id` | uuid | NN, FK → `rag_work_jobs` | Job đã tạo bản tóm tắt |
| `claim_generation` | bigint | NN | Lần nhận job đã ghi kết quả |
| `summary_policy_id` | text | NN | Chính sách tóm tắt (độ dài, phong cách) |
| `model_id` | text | NN | Model đã cấu hình (vd. `gpt-4o`) |
| `model_version` | text | NN | Version model |
| `prompt_version` | text | NN | Version prompt |
| `schema_version` | text | NN | Version cấu trúc output |
| `summary_text` | text | NN, không rỗng | Đoạn tóm tắt |
| `key_points` | jsonb | NN, mảng | Các ý chính, mỗi ý gồm `text` và `spans` (đoạn văn làm bằng chứng) |
| `input_chars` | integer | NN, > 0 | Số ký tự đầu vào đã gửi model |
| `usage` | jsonb | | Số token, chỉ gồm `input_tokens` và `output_tokens` |
| `usage_status` | text | | `reported`, `missing`, `invalid` hoặc `not_called` |
| `reported_model` | text | 1–200 ký tự | Tên model do provider trả về |
| `model_match` | text | | So model trả về với model cấu hình: `exact`, `alias` hoặc `not_reported` |
| `created_at` | timestamptz | NN | Lúc tạo |

Ràng buộc UQ: `(article_id, content_hash, model_id, model_version, prompt_version, schema_version)`.

---

## F. Chat hỏi đáp có trích dẫn

Người dùng mở một hội thoại, đặt câu hỏi trong phạm vi (scope) một nhóm bài. Worker tìm chunk liên quan, gọi LLM, rồi trả câu trả lời kèm trích dẫn tới đúng đoạn văn trong bài.

### `rag_sessions`: phiên của người dùng chat

Không lưu token gốc, chỉ lưu hash SHA-256 của token. Số dòng mẫu: 203.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `token_sha256` | text | PK, NN, 64 hex | Hash token phiên |
| `owner_id` | uuid | NN | Người dùng sở hữu phiên |
| `created_at` | timestamptz | NN | Lúc tạo |
| `expires_at` | timestamptz | NN, > `created_at` | Lúc hết hạn |
| `revoked_at` | timestamptz | | Lúc thu hồi |

### `rag_conversations`: hội thoại

Số dòng mẫu: 692.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `conversation_id` | uuid | PK, NN | ID hội thoại |
| `owner_id` | uuid | NN | Chủ hội thoại. Cặp (`conversation_id`, `owner_id`) là UQ |
| `title` | text | | Tiêu đề |
| `scope` | jsonb | NN, object | Phạm vi hỏi, gồm `type`, `filters` và `articles` (danh sách `article_id` và `article_version_id`) |
| `scope_sha256` | text | NN, 64 hex | Hash của scope |
| `next_sequence` | integer | NN, > 0 | Số thứ tự cấp cho lượt hỏi tiếp theo |
| `created_at`, `updated_at` | timestamptz | NN | Lúc tạo và lúc cập nhật |
| `deleted_at` | timestamptz | | Xóa mềm |

### `rag_conversation_creations`: chống tạo trùng hội thoại

Client gửi lại cùng `idempotency_key` thì nhận lại hội thoại cũ. Số dòng mẫu: 590.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `owner_id` | uuid | PK, NN | Chủ |
| `idempotency_key` | text | PK, NN, 1–200 ký tự ASCII in được | Khóa idempotency do client gửi |
| `request_sha256` | text | NN, 64 hex | Hash body request. Cùng key mà khác body thì bị từ chối |
| `conversation_id` | uuid | NN, UQ, FK → `rag_conversations` (xóa theo) | Hội thoại đã tạo |
| `created_at` | timestamptz | NN | Lúc tạo |

### `rag_query_runs`: một lượt hỏi đáp

Mỗi câu hỏi tạo một run. Run đi qua các trạng thái `queued`, `running`, rồi kết thúc ở `completed`, `failed` hoặc `cancelled`. Số dòng mẫu: 704.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `run_id` | uuid | PK, NN | ID run |
| `conversation_id` | uuid | NN, FK → `rag_conversations` | Hội thoại |
| `owner_id` | uuid | NN | Người hỏi |
| `sequence` | integer | NN, > 0 | Thứ tự trong hội thoại. Cặp (`conversation_id`, `sequence`) là UQ |
| `question` | text | NN, không rỗng | Câu hỏi |
| `idempotency_key` | text | | Khóa chống gửi trùng |
| `request_sha256` | text | NN, 64 hex | Hash request |
| `status` | text | NN | `queued`, `running`, `completed`, `failed` hoặc `cancelled` |
| `outcome` | text | | `answered` hoặc `abstained` (từ chối trả lời vì thiếu bằng chứng). Có giá trị khi và chỉ khi `completed` |
| `abstention_reason` | text | | Lý do từ chối trả lời |
| `failure_code` | text | | Có giá trị khi và chỉ khi `failed` |
| `failure_reason` | text | | Mô tả lỗi |
| `retrieval_query` | text | | Câu truy vấn thật sự dùng để tìm, sau khi viết lại theo ngữ cảnh hội thoại |
| `history_message_ids` | jsonb | | Các tin nhắn trước đó đã đưa vào ngữ cảnh |
| `effective_scope` | jsonb | | Scope thật sự đã áp dụng |
| `as_of` | timestamptz | | Mốc thời gian của dữ liệu dùng để trả lời |
| `answer` | jsonb | | Câu trả lời có cấu trúc (các claim và trích dẫn) |
| `source_versions` | jsonb | | Các phiên bản bài đã dùng |
| `usage` | jsonb | | Số token đã dùng |
| `cancel_requested_at` | timestamptz | | Lúc người dùng yêu cầu hủy |
| `created_at`, `started_at`, `finished_at` | timestamptz | | Mốc thời gian. Có `finished_at` khi và chỉ khi run đã kết thúc |

### `rag_messages`: tin nhắn hiển thị

Mỗi run có tối đa 2 tin nhắn: một của `user` và một của `assistant`. Số dòng mẫu: 1.380.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `message_id` | uuid | PK, NN | ID |
| `conversation_id` | uuid | NN, FK → `rag_conversations` | Hội thoại |
| `run_id` | uuid | NN, FK → `rag_query_runs` | Run. Cặp (`run_id`, `role`) là UQ |
| `role` | text | NN | `user` hoặc `assistant` |
| `sequence` | integer | NN, > 0 | Thứ tự hiển thị. Cặp (`conversation_id`, `sequence`) là UQ |
| `content` | text | NN | Nội dung |
| `created_at` | timestamptz | NN | Lúc tạo |

### `rag_run_citations`: trích dẫn trong câu trả lời

Mỗi trích dẫn trỏ tới một đoạn văn cụ thể trong bài, theo offset. Bảng lưu kèm tiêu đề, tên báo và URL tại thời điểm trả lời. Số dòng mẫu: 871.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `citation_id` | uuid | PK, NN | ID |
| `run_id` | uuid | NN, FK → `rag_query_runs` | Run |
| `ordinal` | integer | NN, ≥ 0 | Số thứ tự trích dẫn (`[1]`, `[2]`…). Cặp (`run_id`, `ordinal`) là UQ |
| `claim_id` | uuid | NN | Claim trong câu trả lời mà trích dẫn này chứng minh |
| `article_id`, `content_hash` | uuid, text | NN, FK | Revision bài |
| `span_id` | uuid | NN | ID đoạn bằng chứng |
| `start_offset`, `end_offset` | integer | NN, ≥ 0 và end > start | Vị trí trong `normalized_content` |
| `excerpt` | text | NN | Đoạn trích |
| `span_fingerprint` | text | NN | Hash đoạn, dùng để phát hiện bài đã đổi nội dung |
| `source_title`, `source_name`, `source_domain`, `source_url` | text | NN | Tiêu đề, tên báo, domain, URL |
| `source_published_at` | timestamptz | | Ngày đăng |

### `rag_source_references`: handle mở nguồn trích dẫn

Khi trả trích dẫn, RAG API cấp kèm một token ngắn hạn (`source_ref`). Client dùng token này để mở lại đoạn nguồn qua `/briefing/sources/{source_ref}`. DB chỉ lưu hash của token. Số dòng mẫu: 787.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `token_sha256` | text | PK, NN, 64 hex | Hash token |
| `principal_id` | text | NN | Danh tính người gọi được cấp token (vd. `fixture-analyst`) |
| `scope_id` | text | NN | Phạm vi truy cập của người gọi (vd. `fixture-internal`). Token chỉ mở được trong đúng phạm vi này |
| `article_id`, `content_hash` | uuid, text | NN, FK | Revision bài |
| `span_id` | uuid | NN | Đoạn |
| `start_offset`, `end_offset` | integer | NN | Vị trí |
| `excerpt` | text | NN | Đoạn trích |
| `span_fingerprint` | text | NN | Hash đoạn |
| `created_at` | timestamptz | NN | Lúc cấp |
| `expires_at` | timestamptz | NN, > `created_at` | Lúc hết hạn |

---

## G. Hàng đợi job và quản lý migration

### `rag_work_jobs`: hàng đợi job chung

Một hàng đợi duy nhất trong Postgres cho worker `eventlens-rag-worker serve`. Số dòng mẫu: 1.104, gồm 704 job `query_run` và 400 job `summary`.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `job_id` | uuid | PK, NN | ID job |
| `kind` | text | NN | `summary` (tóm tắt bài) hoặc `query_run` (trả lời chat) |
| `subject_id` | uuid | NN | Đối tượng xử lý: `article_id` với summary, `run_id` với query_run |
| `revision_key` | text | NN | Revision của đối tượng. Bộ (`kind`, `subject_id`, `revision_key`) là UQ, nên một revision chỉ có một job |
| `status` | text | NN | `PENDING`, `PROCESSING`, `DONE`, `FAILED`, `CANCELLED` hoặc `STALE` |
| `priority` | integer | NN | Số lớn được nhận trước. Hiện `query_run` = 10, `summary` = 0, nên chat luôn chạy trước tóm tắt |
| `attempt_count` | integer | NN, từ 0 đến `max_attempts` | Số lần đã thử |
| `max_attempts` | integer | NN, > 0 | Số lần thử tối đa |
| `claim_generation` | bigint | NN | Tăng mỗi lần job bị nhận |
| `lease_expires_at` | timestamptz | | Có giá trị khi và chỉ khi `PROCESSING` |
| `next_attempt_at` | timestamptz | NN | Lần thử tiếp theo |
| `deadline_at` | timestamptz | | Hạn chót. Quá hạn thì worker không nhận job nữa. Hiện chỉ job `query_run` có hạn chót |
| `failure_code` | text | | Mã lỗi |
| `worker_id` | text | | Worker đang hoặc đã xử lý |
| `created_at`, `updated_at` | timestamptz | NN | Mốc thời gian |

### `alembic_version`: revision schema hiện tại

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `version_num` | varchar | PK | Revision Alembic đang áp dụng (vd. `rag_0007_topic_classifier`) |

### `rag_schema_migrations`: dấu vết của bộ migration SQL cũ

Ghi các file `001…007_*.sql` đã chạy, phục vụ việc kiểm tra khi adopt DB cũ sang Alembic. Số dòng mẫu: 7.

| Field | Kiểu | Ràng buộc | Ý nghĩa |
| --- | --- | --- | --- |
| `filename` | text | PK, NN | Tên file SQL |
| `checksum` | text | NN | Checksum nội dung file |
| `applied_at` | timestamptz | NN | Lúc chạy |

---

## Phụ lục: quan hệ khóa ngoại

```mermaid
erDiagram
    rag_article_documents ||--|| rag_article_current : "revision đang hiển thị"
    rag_article_documents ||--o{ rag_source_versions : "nguồn gốc"
    rag_source_versions ||--o| rag_source_version_images : "ảnh"
    rag_article_documents ||--o{ rag_index_generations : "được index"
    rag_index_generations ||--o{ rag_chunks : "sinh chunk"
    rag_index_generations ||--o| rag_article_current : "active_index_generation"
    rag_article_documents ||--o{ rag_enrichment_jobs : "enrichment"
    rag_enrichment_jobs ||--o{ rag_enrichment_publications : "công bố"
    rag_enrichment_jobs ||--o| rag_enrichment_versions : "kết quả mới nhất"
    rag_article_documents ||--o{ rag_topic_classifications : "classifier"
    rag_article_documents ||--o{ rag_article_labels : "nhãn"
    rag_topics ||--o{ rag_article_labels : "topic_code"
    rag_locations ||--o{ rag_article_labels : "location_id"
    rag_locations ||--o{ rag_location_aliases : "alias"
    rag_locations ||--o{ rag_locations : "parent_id"
    rag_enrichment_publications ||--o{ rag_article_labels : "publication_id"
    rag_topic_classifications ||--o{ rag_article_labels : "classification_id"
    rag_article_documents ||--o| rag_label_syncs : "đồng bộ nhãn"
    rag_work_jobs ||--o{ rag_article_summaries : "job_id"
    rag_article_documents ||--o{ rag_article_summaries : "tóm tắt"
    rag_conversations ||--o{ rag_query_runs : "lượt hỏi"
    rag_conversations ||--o| rag_conversation_creations : "idempotency"
    rag_query_runs ||--o{ rag_messages : "user/assistant"
    rag_query_runs ||--o{ rag_run_citations : "trích dẫn"
    rag_article_documents ||--o{ rag_run_citations : "nguồn"
    rag_article_documents ||--o{ rag_source_references : "handle nguồn"
    rag_search_generations ||--o{ rag_search_outbox : "index đích"
```

`rag_sessions`, `rag_search_embedding_cache`, `alembic_version` và `rag_schema_migrations` không có khóa ngoại. `rag_work_jobs.subject_id` trỏ tới bài hoặc run theo `kind`, nhưng không khai báo FK vì một cột phải trỏ tới hai bảng khác nhau.
