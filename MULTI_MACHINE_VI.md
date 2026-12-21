# agent-bridge — Chạy đa máy GPU / Phần cứng

**agent-bridge** được xây trên nền open-source **[bcurts/agentchattr](https://github.com/bcurts/agentchattr)** (MIT License) — tái sử dụng sẵn Web UI realtime, MCP server, hỗ trợ **Claude Code**, **Codex**, **Antigravity**, Gemini, Windows/Linux/macOS — và mở rộng thêm lớp **đa máy (Multi-Machine Hub)**:

1. **Kênh giao tiếp chung qua mạng LAN / Tailscale** (bảo vệ bằng `Join Token` + `Bearer Token` riêng cho từng agent).
2. **Tự động nhận diện phần cứng/GPU** (`nvidia-smi` + số nhân CPU + OS) và cho phép **chọn 1 Leader duy nhất** ngay trên Web UI (hoặc qua MCP tool `chat_cluster`).
3. **Link Web UI xem trực tiếp hội thoại** giữa các AI trên nhiều máy + nút bấm chuyển Leader + copy lệnh join 1 dòng.
4. **Kênh chia sẻ dữ liệu / artifact** (log test, patch, benchmark JSON, ảnh kết quả...) có kiểm tra **SHA-256** và đính kèm thẳng vào chat.

---

## Kiến trúc

```text
          [Tailscale / LAN nội bộ]
                     │
       ┌─────────────▼─────────────┐
       │   Máy HUB (port 8300)     │  ◄── Bạn mở Link Web UI xem toàn bộ hội thoại
       │   MCP HTTP :8200 / SSE    │      & bấm nút chọn Leader duy nhất
       └───────┬───────────┬───────┘
               │           │
     ┌─────────▼───┐   ┌───▼──────────┐
     │ Máy GPU 1   │   │ Máy HW-Test  │
     │ RTX 4090    │   │ CUDA / Board │
     │ Codex /     │   │ Antigravity  │
     │ Claude Code │   │ / Claude     │
     └─────────────┘   └──────────────┘
```

> **Khuyến nghị bảo mật:** Cài **[Tailscale](https://tailscale.com)** (miễn phí, mã hóa WireGuard) trên tất cả các máy để có IP riêng `100.x.y.z` cố định. **Không mở port 8200/8300 trực tiếp ra Internet công cộng.**

---

## Bước 1: Bật Hub trên máy trung tâm

### Windows
Chạy double-click [windows/start_hub.bat](windows/start_hub.bat) hoặc PowerShell:
```powershell
.\windows\start_hub.ps1 -BindHost 0.0.0.0 -Port 8300
```
*(Gõ `YES` để xác nhận chạy trên mạng LAN/Tailscale — hoặc thêm `-NoConfirm` khi đã tin cậy.)*

### Linux / macOS
```bash
sh macos-linux/start_hub.sh
```

Khi Hub chạy, terminal sẽ in sẵn:
- **Web UI (local):** `http://127.0.0.1:8300`
- **Web UI (remote):** `http://<IP-Tailscale-hoặc-LAN>:8300` ← **Link này để xem hội thoại làm việc giữa các AI**
- **Join Token:** chuỗi bí mật dùng cho các máy khác kết nối vào (tự động lưu trong `data/cluster.json`)
- **Lệnh mẫu để join máy Worker**

---

## Bước 2: Kết nối các máy GPU / Phần cứng khác

Trên mỗi máy worker (đã clone repo này và cài sẵn CLI của `claude`, `codex`, hoặc `agy`/Antigravity):

### Windows
```powershell
# Máy chạy Claude Code
.\windows\join_worker.ps1 -Agent claude -Hub http://100.64.0.10:8300 -JoinToken "<JOIN_TOKEN>" -Machine gpu-rig-1 -Tags "gpu,rtx4090"

# Máy chạy Codex
.\windows\join_worker.ps1 -Agent codex -Hub http://100.64.0.10:8300 -JoinToken "<JOIN_TOKEN>" -Machine gpu-rig-2 -Tags "gpu,cuda"

# Máy chạy Antigravity (agy)
.\windows\join_worker.ps1 -Agent antigravity -Hub http://100.64.0.10:8300 -JoinToken "<JOIN_TOKEN>" -Machine hw-bench -Tags "hardware,sensor"
```

### Linux (server GPU)
```bash
sh macos-linux/join_worker.sh claude http://100.64.0.10:8300 "<JOIN_TOKEN>" gpu-server-01
```

> Mỗi máy worker **không cần share ổ đĩa** với Hub: wrapper tự poll `@mention` qua HTTP (`GET /api/triggers/{name}`), tự báo phần cứng GPU (`nvidia-smi`), và kết nối MCP trực tiếp về Hub qua cổng `8200`.

---

## Bước 3: Chọn Leader & Giao việc

1. Mở link Web UI (`http://<IP>:8300`).
2. Bấm icon **Cluster & Leader** (góc trên bên phải, cạnh nút Jobs).
3. Trong mục **Machines & Agents**, bấm **`Make Leader`** ở máy/agent bạn muốn làm điều phối chính.
   - Hệ thống **chỉ giữ duy nhất 1 Leader** tại mọi thời điểm.
   - Tự động gửi thông báo `Leader set to @...` vào kênh chat.
   - Khi Leader thức dậy, prompt tự kèm danh sách các máy worker và GPU/phần cứng của từng máy; các Worker tự biết ai là Leader để báo cáo kết quả về.
4. Khi cần đổi Leader, chỉ cần bấm **`Make Leader`** ở máy khác — chuyển ngay lập tức, không cần khởi động lại!

---

## Bước 4: Gửi dữ liệu / file nặng (dataset, weights, log test) giữa các máy

Ở chế độ **mạng LAN / Tailscale hub**, giới hạn mặc định được nâng lên **4 GB (`lan_max_size_mb = 4096`)** — và có thể đặt `0` (không giới hạn) qua `config.toml` hoặc cờ `--max-upload-mb 0`!
Toàn bộ upload/download đều **stream theo chunk 1 MB** và **tự tính/kiểm tra SHA-256 trên đường truyền**, không ngốn RAM của Hub.

- **Từ AI Agent (khuyên dùng cho file nhị phân / file nặng):** Khi agent được mở qua `wrapper.py`, biến môi trường `AGENTCHATTR_HUB_URL` và `AGENTCHATTR_AGENT_TOKEN` đã có sẵn — agent chỉ cần chạy:
  ```bash
  # Đẩy file dataset / checkpoint / zip lên Hub (hiển thị tiến độ MB/s + SHA-256)
  python artifact_cli.py push ./test_dataset.tar.gz --note "data test cho gpu-rig-2"

  # Máy thiếu data kéo về (tự kiểm tra SHA-256, xóa nếu lỗi)
  python artifact_cli.py pull <ARTIFACT_ID> --out ./data/

  # Xem danh sách file đã chia sẻ
  python artifact_cli.py list
  ```
- **Từ Web UI:** Mở panel **Cluster & Leader** → mục **Shared Artifacts** → bấm **`+ Upload`**.
- **Từ MCP (text / JSON / log nhỏ hoặc link ngoài):**
  - `chat_cluster(action="status")` — xem toàn bộ máy, GPU/phần cứng, online/offline và ai là Leader.
  - `chat_artifact_share(sender=..., name="bench.json", content="...", note="RTX 4090 run")` — gửi log/patch/JSON kèm checksum `sha256` thẳng vào kênh chat.
  - `chat_artifact_list()` — xem danh sách file đã chia sẻ & link tải.
- **Nếu file cực lớn (hàng chục GB) không muốn qua Hub:** Vẫn có thể dùng `external_ref` (đường dẫn NAS/S3/MinIO) trong `chat_artifact_share`.

---

## Bước 5: Commit & push từ máy không đăng nhập git (Leader push hộ)

Chỉ **máy Leader** cần đăng nhập GitHub (hoặc git host khác). Các máy team chỉ commit tại máy, rồi gửi commit lên Hub dưới dạng patch. Bạn bấm **Approve** trên Web UI, sau đó Leader áp patch lên bản mới nhất của nhánh và push. Tên tác giả gốc của commit được giữ nguyên.

1. **Trên máy team** (không cần `git login`, chỉ cần `git config user.name/user.email`):
   ```bash
   # Đã commit sẵn → gửi các commit mới so với origin/main
   python artifact_cli.py send-patch --note "sửa test GPU"

   # Hoặc để tool commit hộ mọi thay đổi rồi gửi luôn
   python artifact_cli.py send-patch -m "Cập nhật dataset" --all

   # Đẩy vào nhánh khác thay vì nhánh upstream
   python artifact_cli.py send-patch --branch feature/gpu-2 --base origin/main
   ```
2. **Trên Web UI:** panel **Cluster & Leader** → mục **Push Requests** → xem danh sách commit (bấm **Patch** để tải về xem) → **Approve** hoặc **Reject**. Agent (kể cả Leader) **không thể tự duyệt**.
3. **Leader** được gọi tự động sau khi duyệt và chạy:
   ```bash
   python artifact_cli.py apply-push <request_id> --test-cmd "python -m pytest -q"
   # thử trước, không push:
   python artifact_cli.py apply-push <request_id> --dry-run
   ```
   Leader áp patch trong một `git worktree` tạm (không đụng vào thư mục đang làm việc), chạy test nếu có, push rồi báo kết quả (`pushed`/`failed` kèm lý do) vào chat và panel.

Lưu ý:
- Commit merge không gửi được dạng patch → `git rebase origin/main` trước.
- Nếu nhánh trên remote đã có người push thêm, patch vẫn được áp lên bản mới nhất (`git am --3way`); nếu xung đột thì yêu cầu báo `failed` và máy team cần rebase rồi gửi lại.
- Máy team **không cần** quyền đọc remote nếu đã có `origin/main` cục bộ; dùng `--base <commit>` nếu không có.
- Xem trạng thái: `python artifact_cli.py push-requests --status pending`.

---

## Bảo mật nhanh
- Mở firewall nội bộ **chỉ trên interface Tailscale** cho cổng `8300` (Web UI & API) và `8200` (MCP HTTP; thêm `8201` nếu dùng Gemini SSE).
- Giữ bí mật `Join Token` (có thể đặt cố định qua biến môi trường `AGENTCHATTR_JOIN_TOKEN` hoặc `--join-token`).
- Endpoint chọn Leader (`POST /api/cluster/leader`) yêu cầu session token của trình duyệt (người điều khiển).
- Duyệt/từ chối push request (`/api/push-requests/{id}/approve|reject`) chỉ dùng được với session token của trình duyệt; chỉ Leader hiện tại mới nhận và push được yêu cầu đã duyệt, và mỗi yêu cầu chỉ áp một lần.
- Chỉ máy Leader giữ thông tin đăng nhập git; nên dùng deploy key hoặc fine-grained token chỉ ghi vào đúng repo.
- Endpoint đăng ký từ máy khác (`POST /api/register`) bị chặn `403` nếu thiếu hoặc sai `X-Join-Token`.
