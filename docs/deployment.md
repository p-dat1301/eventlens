# Triển khai EventLens News

Hướng dẫn này dùng cho máy nghiệm thu của nhóm mapping hoặc demo nội bộ. Docker Compose chạy PostgreSQL 17 với pgvector, RAG API, CRUD API, worker và web Nginx. Các cổng chỉ lắng nghe trên `127.0.0.1`. Dữ liệu tồn tại qua các lần dừng và khởi động lại.

## 1. Khởi động từ checkout sạch

Cần Git, Docker với Compose v2, Python 3.12, `uv` và `curl`. Cần thêm Bun để chạy `make check` trên máy host. Docker phải chạy trước khi bắt đầu.

```sh
git clone --branch main https://github.com/p-dat1301/eventlens.git
cd eventlens
uv sync --locked --group dev
sh scripts/news/demo.sh up
sh scripts/news/demo.sh status
```

Lần đầu, script tạo `.private/news-demo.env` với thông tin kết nối và khóa dịch vụ nội bộ, build image rồi chạy migration. Web ở `http://127.0.0.1:18080/news`, CRUD API ở cổng `18000`, RAG API ở cổng `18001`, PostgreSQL ở cổng `55442`. Mode mặc định `none` cho phép duyệt catalog, ảnh và tin mới. Có thể chọn `fixture` để thử phản hồi mô phỏng.

## 2. Nạp batch và ảnh đại diện

Giải nén batch để `articles.jsonl` và `manifest.json` nằm trong cùng một thư mục. Nếu bên gửi đặt tên khác cho manifest, đổi tên file thành `manifest.json` khi giải nén. Dùng [contract handoff v2](rag-data-handoff.md) cho batch có ảnh. Mỗi bài v2 cung cấp `lead_image_url` HTTPS hoặc `null`. Web tải ảnh trực tiếp từ URL trong batch.

```sh
# Dùng fixture nếu chưa nhận batch thật.
BATCH_DIR="$PWD/fixtures/rag/handoff-v2"
uv run --locked eventlens-rag handoff-validate \
  --articles "$BATCH_DIR/articles.jsonl" \
  --manifest "$BATCH_DIR/manifest.json"
```

Đặt `NEWS_DEMO_HANDOFF_DIR` trong `.private/news-demo.env` thành đường dẫn tuyệt đối của thư mục vừa kiểm tra rồi chạy:

```sh
sh scripts/news/demo.sh import
curl -fsS http://127.0.0.1:18080/api/v1/topics
curl -fsS 'http://127.0.0.1:18080/api/v1/articles?limit=2'
```

Lệnh import cũng lập chỉ mục. Import lặp cùng batch giữ nguyên số bản ghi. Kiểm tra feed và trang chi tiết với một bài có ảnh thật, một bài thiếu ảnh và một revision mới từ batch tiếp theo. Ảnh minh họa trong fixture chỉ dùng để kiểm tra mapping. Nếu CDN lỗi, web giữ khung và hiện thông báo tải ảnh.

## 3. Bật OpenAI live

Lưu key vào `.private/openai.env` dưới dạng một dòng `OPENAI_API_KEY=...` hoặc chỉ chứa key. Giới hạn quyền đọc file bằng `chmod 600 .private/openai.env`. Compose mount file vào worker và container công cụ. Truyền file qua cơ chế secret của môi trường triển khai. Tránh chạy `source` với file key vì activation đọc trực tiếp từ file và kiểm soát các biến môi trường của provider.

```sh
sh scripts/news/demo.sh mode live
sh scripts/news/demo.sh reindex
sh scripts/news/demo.sh logs rag-worker
```

Nếu kho chưa có bài, chạy `import` sau khi bật live để nhập và lập chỉ mục trong một bước. Khi chuyển từ `fixture` sang live, `reindex` tạo lại vector bằng `text-embedding-3-small` với 1.536 chiều. Chat dùng `gpt-4o` qua PostgreSQL pgvector và tìm kiếm từ khóa. Tóm tắt theo bài mặc định tắt. Bật bằng `NEWS_DEMO_LIVE_SUMMARY=live` trong file cấu hình demo rồi áp dụng lại `mode live`. Tóm tắt tạo thêm lượt gọi theo revision. Xem [kiểm tra activation, cấu hình model và ngân sách](live-openai.md).

Mở `/news` rồi hỏi “Xin chào”, “Gần đây có tin gì?”, một câu cụ thể về bài đã nhập và một câu nối tiếp về bài đó. Kiểm tra bài trả về, trích dẫn và thông báo khi kho thiếu dữ liệu. Thử câu ngoài kho với một chủ đề vắng mặt trong batch. Hai chế độ `none` và `fixture` có thể dùng để nghiệm thu giao diện mà không phát sinh phí OpenAI.

## 4. Vận hành và sao lưu

```sh
sh scripts/news/demo.sh status
sh scripts/news/demo.sh logs rag-worker
sh scripts/news/demo.sh stop
sh scripts/news/demo.sh start
# Sau khi cập nhật checkout và sao lưu dữ liệu:
sh scripts/news/demo.sh rebuild
```

Sao lưu trước khi áp dụng migration hoặc thay đổi dữ liệu. Lệnh dưới đây xuất dump từ PostgreSQL đang chạy vào file chỉ tài khoản hiện tại đọc được. Kiểm tra danh mục dump bằng `pg_restore --list` trong container, và thử khôi phục vào một DB tạm trước khi dùng để phục hồi vận hành.

```sh
umask 077
mkdir -p .private/backups
docker compose --env-file .private/news-demo.env -f docker/news-demo.compose.yaml \
  exec -T postgres pg_dump -U eventlens_demo -d eventlens_news_eval -Fc \
  > ".private/backups/news-$(date -u +%Y%m%dT%H%M%SZ).dump"
```

Giữ volume `eventlens-news-demo_news-demo-pg` để bảo toàn catalog, hội thoại và vector. Dùng `stop` hoặc `restart` khi bảo trì thông thường. Dump, key, batch thật, weights và transcript benchmark thuộc kho nội bộ.

## 5. Nghiệm thu và giới hạn hiện tại

| Hạng mục | Cách kiểm tra |
| --- | --- |
| Mã nguồn và contract | `make check`, `make news-openapi`, `make rag-db-test` |
| Demo từ checkout | `make news-e2e` dùng stack tạm, chạy ở mode `none` và `fixture` |
| Chất lượng retrieval và chat | Đọc [benchmark retrieval](benchmark-20261115.md) và [taxonomy câu hỏi](chat-question-taxonomy.md). Bộ câu hỏi máy soạn hỗ trợ kiểm tra hồi quy. Cần qrels được rà soát để chốt cấu hình production. |
| Tag chủ đề | [Hướng dẫn tagging](topic-tagging.md) mô tả overlay CPU và artifact. E5 là ứng viên, fastText là baseline. Chỉ bật công bố tag khi có kết quả gold và artifact được duyệt. |

Importer hiện nhận batch thủ công vào DB tên kết thúc bằng `_eval`. Để triển khai công khai, cần chốt xác thực người dùng, giới hạn lưu lượng và chi phí, quyền truy cập bài, quy định bảo vệ thông tin cá nhân, cùng luồng nhập dữ liệu định kỳ với nhóm mapping. Các câu hỏi xin thông tin riêng tư trực tiếp đã có phản hồi riêng. Cần kiểm tra thêm các cách diễn đạt khác và thông tin nhạy cảm xuất hiện trong trích dẫn trước khi mở truy cập công khai.
