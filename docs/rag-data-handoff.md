# Bàn giao dữ liệu bài viết cho EventLens

Nhóm dữ liệu xuất bài đã thu thập theo `eventlens-rag-handoff-v2`. EventLens kiểm tra batch, nhập dữ liệu vào PostgreSQL, chia đoạn và lập chỉ mục. Luồng này đã dùng để nạp demo và hiện hỗ trợ cơ sở dữ liệu thử nghiệm có tên kết thúc bằng `_eval`.

## Bên mapping xuất gì?

Đóng gói hai file cùng thư mục hoặc trong một ZIP:

- `articles.jsonl` mã hóa UTF-8, mỗi dòng là một bài có toàn văn dạng văn bản thuần. Xem [các trường của bản ghi](api-contract-va-services.md#schema-handoffarticle).
- `manifest.json` khai báo schema v2, `export_id`, SHA-256 và số byte của chính file JSONL, tổng số bài, phân bố theo nguồn, ngôn ngữ và trạng thái xử lý, mốc thời gian, số bài có và thiếu ảnh. Tính lại các giá trị từ file cuối cùng sau khi xuất. Xem [các trường của manifest](api-contract-va-services.md#schema-handoffmanifestv2).

| Dữ liệu nguồn | Trường trong batch và quy tắc |
| --- | --- |
| Danh tính bài và nguồn | `article_id` và `source_id` là UUID ổn định qua các lần xuất. Nếu ID nguồn dùng kiểu khác, mapper cần giữ một quy tắc ánh xạ UUID ổn định. `canonical_url` thuộc `source_domain` hoặc tên miền con. |
| Phiên bản bài | `article_version_id` là UUID bất biến cho từng phiên bản upstream. Khi toàn văn thay đổi, giữ `article_id`, cấp `article_version_id` mới và cung cấp thời điểm upstream mới hơn. Import dùng `updated_at_source`, hoặc `fetched_at` nếu thời điểm cập nhật là `null`. |
| Nội dung và nguồn gốc | Gửi `title`, `content`, `language`, `content_hash`, `word_count`, thông tin parser, normalizer và trạng thái chất lượng theo schema. EventLens giữ hash upstream và tự tính hash theo nội dung NFC dùng cho truy xuất, trích dẫn. |
| Thời gian | Dùng ISO 8601 UTC. Nếu chưa biết thời gian xuất bản hoặc cập nhật, ghi `null` ở trường tương ứng. `fetched_at` là thời gian thu thập thực tế. |
| Ảnh đại diện | Mỗi dòng v2 đều có `lead_image_url`, là URL HTTPS tối đa 2048 ký tự hoặc `null`. Nếu có ảnh, dùng URL mà trình duyệt tải được. Ảnh gắn với đúng phiên bản upstream. |

Khi retry, gửi lại đúng batch. Khi gửi batch mới, cấp `export_id` riêng. `selection.exclude_export_ids` là danh sách các export đã được loại ra khi lấy mẫu. Với luồng cập nhật cần gửi lại bài từ các batch trước, để danh sách này rỗng và đặt `excluded_article_count` bằng 0 nếu không loại bài.

Phần ingest, chunk, embedding, tóm tắt, gắn tag và đánh giá retrieval thuộc EventLens. Nhóm mapping cần cung cấp schema và dữ liệu nguồn theo bảng trên.

## Chạy thử trên checkout

Bộ mẫu trong [fixtures/rag/handoff-v2](../fixtures/rag/handoff-v2/) có một bài với URL ảnh minh họa và một bài có ảnh bằng `null`. URL minh họa dùng để kiểm tra mapping, còn kiểm tra tải ảnh trên web cần URL thật từ batch nguồn.

```sh
uv sync --locked
uv run eventlens-rag handoff-validate \
  --articles fixtures/rag/handoff-v2/articles.jsonl \
  --manifest fixtures/rag/handoff-v2/manifest.json
```

Kết quả mong đợi là `ok: true`, `valid_records: 2` và `error_count: 0`. Bên mapping thay hai đường dẫn bằng batch của mình để chạy cùng phép kiểm. Validator kiểm SHA-256, số byte, số dòng, thống kê manifest và điều kiện của từng bài. Báo cáo cho biết mã lỗi và dòng tương ứng.

Với một PostgreSQL có pgvector và cơ sở dữ liệu thử nghiệm trống tên đuôi `_eval`, đặt DSN vào `EVENTLENS_RAG_EVAL_DATABASE_URL` rồi chạy:

```sh
EVENTLENS_RAG_DATABASE_URL="$EVENTLENS_RAG_EVAL_DATABASE_URL" uv run eventlens-rag migrate
uv run eventlens-rag handoff-import \
  --articles fixtures/rag/handoff-v2/articles.jsonl \
  --manifest fixtures/rag/handoff-v2/manifest.json
```

Lần đầu báo `revisions_inserted: 2`, `provenance_inserted: 2` và `images_inserted: 1`. Chạy lại cùng lệnh cho ba số đều bằng 0. Batch lỗi hoặc xung đột phiên bản ghi nhận lỗi và rollback toàn bộ. Sau import, EventLens chạy `eventlens-rag rebuild` bằng cùng cơ sở dữ liệu để tạo vector. Cấu hình OpenAI cho bước này và truy vấn live nằm trong [hướng dẫn OpenAI](live-openai.md).

## Phạm vi nghiệm thu với bên dữ liệu

Hai bên dùng một batch nhỏ từ mapper thật, gồm bài có ảnh, bài thiếu ảnh và một cập nhật nội dung ở batch tiếp theo. Nghiệm thu bằng báo cáo validate, số bài và ảnh sau import, kết quả import lặp, revision hiện hành sau cập nhật, và truy vấn tìm lại bài đã lập chỉ mục.

Nếu tích hợp cần đồng bộ thường xuyên, hai bên cần thống nhất tiếp cách chuyển batch, lịch chạy và retry, cách biểu diễn xóa bài, và cách gửi bản sửa chỉ đổi tiêu đề hoặc metadata. Importer hiện nhận batch thủ công vào DB `*_eval` và từ chối thay đổi metadata của bài khi hash toàn văn không đổi. Luồng `ArticleBundle` qua worker là một contract riêng.
