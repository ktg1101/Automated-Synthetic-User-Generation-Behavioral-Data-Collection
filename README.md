# n8n User Lab

Faker (sinh user giả) -> Playwright (đăng ký + duyệt WordPress) -> PostHog (event/person) -> n8n (gom data) -> CSV.

## Chạy
```bash
cp .env.example .env        # sửa mật khẩu, WP_LAB_TOKEN, điền key PostHog
docker compose up -d --build
```
- WordPress: http://localhost:8080  (admin theo .env)
- n8n: http://localhost:5678 (tạo owner lần đầu) -> mở workflow "User Lab ..." -> Execute workflow
- CSV: ./output/users_YYYYMMDD_HHMMSS.csv

Linux: `chmod 777 output` nếu n8n không ghi được file.
Không có key PostHog: workflow vẫn chạy, các cột posthog_* để trống.
