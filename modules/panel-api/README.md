# panel-api — FastAPI wrap cho control panel (mechanism only, cùng host)

Daemon chạy **as root**, listen `127.0.0.1:8741`. Mọi endpoint chỉ gọi
backend operator (`sh.py` là nơi duy nhất biết đường dẫn binary),
không re-implement policy. Chỉ còn một server: `app.py` (FastAPI).

## P2 — site ops sync (idempotent)

* `POST/PATCH/DELETE /customers/{id}/sites[/{domain}]`, `POST/DELETE port-apps`,
  `POST reload {php-8.x|app-<domain>}` — mỗi call exec script đúng 1 lần.
* Validation `domain/port/command/minor` lỗi → `400 {error, exitCode:2}`
  (lỗi shape JSON pydantic vẫn `422`). Script là source-of-truth cuối.
* EOL warn (PHP 8.2) không chặn: `stderr` giữ nguyên + bóc thành `warnings[]`
  để panel hiển thị đẹp thay vì parse stderr.
* DELETE dùng query `?delete_data=true&dry_run=true`, không dùng body:
  `DELETE /v1/customers/001/sites/shop.example.com?delete_data=true`.

## P3 — async jobs (provision/infra)

* Queue `202 + jobId`, poll `GET /v1/jobs/{id}`; `GET /v1/jobs` chỉ summaries
  (không stdout — creds DB chỉ lấy qua `get(jobId)` đúng 1 lần, panel cất vault).
* `POST /v1/customers` hỗ trợ `Idempotency-Key` (32 ký tự hex thường) khi đặt
  `SANDPOD_PROVISION_DB` trỏ tới file SQLite bền vững. Đọc kết quả qua
  `GET /v1/provision-operations/{operationId}`. Gửi lại cùng key và tham số
  giữ nguyên job khi đã có kết quả hoặc job còn chạy. Với CLI cùng phiên bản
  và `SANDPOD_RESUMABLE_PROVISION=1`, yêu cầu mới điền đủ service user, hai cổng
  và image dùng dấu sở hữu bền vững. Nếu API hoặc CLI dừng giữa chừng, status
  chuyển sang `retryable` sau khi tiến trình đang chạy nhả khóa. Gửi lại cùng
  key và tham số để nhận job ID mới. Xung đột quyền sở hữu cho kết quả cuối
  `conflict`. Các yêu cầu cũ thiếu dấu sở hữu giữ hành vi `unknown` khi không
  xác minh được kết quả. Lỗi quá tải trước khi tạo job không giữ key. Ledger
  không lưu stdout/stderr.
* Unit cấp phát thật chạy API có xác thực trên loopback. Unit cho `useradd`
  ghi cơ sở dữ liệu tài khoản trong `/etc`, cho CLI tạo home trong `/home`,
  và cho Podman rootless ghi dữ liệu tạm và runtime trong `/var/tmp` và
  `/run/user`. `newuidmap` và `newgidmap` cần được chạy setuid khi chuyển sang
  user của customer. Sau mỗi lần Uvicorn giảm tải theo ngưỡng request hoặc
  tiến trình dừng, systemd tự khởi động lại. Unit lab tổng hợp vẫn dùng sandbox
  riêng và không được cấp các quyền ghi host này.
* `POST /v1/customers/{id}/sites` và `PATCH /v1/customers/{id}/sites/{domain}`
  nhận `Idempotency-Key` với cùng định dạng và dùng chung cấu hình SQLite.
  `GET /v1/site-operations/{operationId}` trả `pending` hoặc `done`.
  Với `503` hoặc mất phản hồi, gửi lại đúng key và tham số. API kiểm tra hiện
  trạng, tuần tự hóa thao tác trên cấu hình của customer và xác minh mapping
  PHP sau khi lệnh reload hoàn thành. Key đã `done` trả thành công mà không
  chạy lại lệnh. Domain đã thuộc port app, scope thay đổi hoặc key trùng cho
  yêu cầu khác trả `409`. API trả `503` khi ledger chưa được bật.
* Lock theo instance: provision/remove/backup/ssh-key trùng → `409`;
  2 rollout song song → `409`; reload nginx cũng `409` khi đang chạy.
* Fail-fast `400` trước khi queue (sai cpus/memory/port... không tạo job rác).
* `POST /host-nginx/reload` chain gen→reload trong 1 job, dừng khi gen lỗi.
* Journal KHÔNG bao giờ chứa stdout/stderr (creds an toàn); job history
  in-memory, prune 200, restart daemon là mất.

## Stack: FastAPI + uvicorn (đã chốt)

* Validation pydantic → lỗi input trả `422` (panel debug nhanh hơn parse stderr).
* `/docs` Swagger UI ngay trên host cho panel dev bấm thử.
* Jobs async trong `jobs.py` (provision/remove/backup/db/rollout); poll `GET /v1/jobs/{id}`.
* `X-Request-ID`: client gửi hoặc server tự sinh, echo trong header +
  JSON lỗi, log kèm method/path/exit vào journal.

## Chạy (host, operator)

```sh
# Daemon đọc scripts từ checkout tại /opt/sandpod/repo (khớp
# WorkingDirectory trong unit file) — thiếu là fail 200/CHDIR lúc start.
git clone <repo-url> /opt/sandpod/repo  # hoặc symlink tới checkout có sẵn
make -C /opt/sandpod/repo/modules/sandpodctl build  # backend binary daemon gọi
python3 -m venv /opt/sandpod/panel-api-venv
/opt/sandpod/panel-api-venv/bin/pip install -r /opt/sandpod/repo/modules/panel-api/requirements.txt
openssl rand -hex 32 > /etc/sandpod/panel-api.token && chmod 0600 /etc/sandpod/panel-api.token
stat -c %a /etc/sandpod/panel-api.token  # phải in ra 600, service fail-closed nếu khác
cp /opt/sandpod/repo/modules/panel-api/sandpod-panel-api.service /etc/systemd/system/
systemctl daemon-reload && systemctl start sandpod-panel-api.service
```

Unit chạy root, nghe loopback `127.0.0.1:8741` và từ chối khởi động khi token
thiếu hoặc không có mode `0600`. `ProtectSystem=strict` giữ phần hệ thống
ngoài các đường dẫn cấp phát ở chế độ chỉ đọc. Lệnh chạy dưới UID customer
vào mount namespace của host trước khi hạ quyền, để dùng đúng user manager
và kho Podman rootless. Lệnh trực tiếp ngoài unit giữ namespace hiện tại.
Unit đặt ledger cấp phát tại `/var/lib/sandpod-panel-api/provision.sqlite3`.
Giữ file này qua các lần nâng cấp để bảo toàn lịch sử khóa cấp phát.

## Self-protection (đúng phạm vi, thay rate-limit IP)

Per-site rate-limit/DDoS/WAF thuộc edge team (ngoài scope `docs/scope.md` §3,
loopback 1 client nên vô tác dụng) — daemon chỉ tự giới hạn tài nguyên nó giữ:

* Job đồng thời toàn cục: tối đa `10` queued/running (`jobs._MAX_CONCURRENT`),
  vượt → `409`. Lock theo instance vẫn giữ (`409` khi trùng).
* Body-size limit: `1 MiB` (`SANDPOD_MAX_BODY_BYTES`), vượt → `413`.
* Timeout: sync script `120s`, job thường `1800s`, rollout `7200s`.

## Logs / debug

```sh
journalctl -u sandpod-panel-api.service -f  # audit JSON: rid/method/path/code/latency
systemctl status sandpod-panel-api.service
curl -H "Authorization: Bearer $(cat /etc/sandpod/panel-api.token)" http://127.0.0.1:8741/v1/health
```

Journal KHÔNG bao giờ chứa stdout/stderr job (creds DB chỉ lấy 1 lần qua
`GET /v1/jobs/{id}`, panel cất vault ngay). Job history in-memory, prune 200,
restart daemon là mất.

## Debug không cần root-data (?dry_run=1)

Mọi endpoint mutating hỗ trợ `?dry_run=true`: validate đầy đủ rồi trả
`cmd[]` sẽ chạy, không exec. Dùng khi panel dev fixture:

```sh
B=http://127.0.0.1:8741/v1
curl $B/health
curl $B/customers
curl "$B/customers/001/sites?dry_run=true" -H 'Content-Type: application/json' \
  -d '{"domain":"demo.test","php":"8.3"}'
# -> {"dryRun":true,"cmd":[".../sandpodctl","add-site","svc-c001","customer-001","demo.test","--php","8.3"]}
curl -X POST $B/customers/001/backups          # -> 202 {jobId}
curl $B/jobs/<jobId>                           # poll
```

Token: `curl -H "Authorization: Bearer $(cat /etc/sandpod/panel-api.token)" ...`
(`/v1/health` và `/docs` public để readiness/debug.)

## Verify repo-only

```sh
/tmp/sapi-venv/bin/python -m pytest modules/panel-api/tests/ -q  # 30 passed: api/contract/p2-hardening/p4-ops/p3-jobs
make -C modules/sandpodctl build  # backend binary cho daemon (SANDPOD_SANDPODCTL)
/tmp/sapi-venv/bin/python -m py_compile modules/panel-api/*.py
```

Backend: daemon gọi `sandpodctl <subcommand>` (argv giữ nguyên như script bash cũ).
Rollback: checkout commit trước refactor (bash scripts đã bị xóa).
