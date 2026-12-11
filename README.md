# Server Monitor Widget

**Tải về:** [bản mới nhất](https://github.com/toaingo2108/server-monitor-widget/releases/latest) — file `ServerMonitorWidget.zip` (có cả Windows và Ubuntu). Widget tự báo khi có bản mới.


Widget nhỏ trên desktop theo dõi tình trạng các **Ubuntu / Linux server** qua **SSH**: CPU, RAM, ổ đĩa, mạng, uptime, dịch vụ systemd và Docker container. Có bản **Windows** (kèm biểu tượng ở khay hệ thống) và **Ubuntu** (kèm hiển thị trên thanh trên cùng). Không cần cài gì lên server.

## Cần gì
- Máy bạn SSH được vào server **bằng SSH key** (không hỏi mật khẩu). Chưa có thì widget có nút **Thiết lập SSH key** làm giúp: chỉ cần nhập mật khẩu server 1 lần.
- Windows 10/11: có sẵn OpenSSH Client. Nếu thiếu: Settings → System → Optional features → thêm **OpenSSH Client**.
- Ubuntu: có sẵn `ssh`.

## Thêm server
1. Bấm **+ Thêm server** (hoặc **⚙ → + Thêm server**).
2. Điền **Host** (IP hoặc tên miền), **Port** (mặc định 22), **User**. *SSH key* để trống nếu dùng key mặc định (`~/.ssh/id_ed25519`).
3. Muốn theo dõi dịch vụ: điền tên vào **Services**, cách nhau bằng dấu cách, ví dụ `nginx mysql docker`.
4. Nếu widget báo **"Chưa đăng nhập bằng SSH key"**: bấm **Thiết lập SSH key** → cửa sổ Terminal mở ra → nhập mật khẩu server 1 lần → widget tự kết nối lại.

## Widget hiển thị
- Mỗi server: chấm trạng thái (xanh = ổn, đỏ = mất kết nối / có sự cố), thanh **CPU**, **RAM**, **ổ đĩa**; tốc độ mạng, uptime, hệ điều hành; dịch vụ (xanh/đỏ); Docker (bao nhiêu container đang chạy, container nào dừng).
- **Biểu đồ 60 phút** dưới mỗi server: CPU và RAM (xanh dương, tím), mạng ↓↑. Rê chuột lên biểu đồ để xem số liệu từng thời điểm (trên Windows và widget Ubuntu).
- **Nhiều server** tự xếp thành lưới ngang (2 server → 2 cột, 5 → 3 cột, 10 → 4 cột, không vượt bề ngang màn hình). Đổi số cột ở **⚙ → Bố cục** hoặc chuột phải → **Bố cục**.
- Nút **>_** cạnh mỗi server: mở Terminal SSH vào server đó.
- Nút **☰** (hoặc bấm vào dòng Docker hay một dịch vụ): mở cửa sổ **Quản lý** — danh sách dịch vụ và toàn bộ container, lọc Tất cả / Đang chạy / Đã dừng, mỗi dòng có **Khởi động lại**, **Dừng / Chạy**, **Log**. Dừng và Khởi động lại sẽ hỏi xác nhận. Lệnh chạy trong một cửa sổ Terminal SSH, nếu cần quyền `sudo` thì nhập mật khẩu server tại đó; widget tự cập nhật trạng thái sau đó. Xem log: nhấn **Ctrl+C** để thoát.
- **⟳** kiểm tra lại ngay; **—** thu gọn còn mỗi server một vòng tròn (giá trị cao nhất của CPU/RAM/ổ đĩa; đỏ có dấu **!** khi có sự cố); **⚙** cài đặt; **✕** ẩn widget.
- **Cảnh báo**: hiện thông báo hệ thống khi server mất kết nối, CPU/RAM/ổ đĩa vượt ngưỡng (mặc định 90%, chỉnh trong ⚙), dịch vụ chết hoặc container đang chạy bị dừng; và báo lại khi đã ổn. Tắt được trong ⚙.
- Chuột phải: kích thước hiển thị, luôn nổi trên cùng, tự chạy khi khởi động…

### Windows 10/11 — `Windows\ServerMonitorWidget.exe`
- **Nhấp đúp** là chạy. Lần đầu nếu Windows hiện *"Windows protected your PC"* → **More info → Run anyway**.
- **Khay hệ thống** (góc phải thanh tác vụ, có thể nằm trong **^**): vòng tròn của server đang tệ nhất, rê chuột xem từng server. Bấm vào: **Ẩn/Hiện widget**, **Kiểm tra lại ngay**, **Cài đặt server…**, **Thoát**. Nút ✕ chỉ ẩn widget vào khay.

### Ubuntu — `Ubuntu/ServerMonitorWidget`
- Giải nén zip **ngay trong Ubuntu**, rồi **nhấp đúp** file `ServerMonitorWidget`. Thiếu thư viện thì widget tự hỏi cài.
- **Hiện trên thanh trên cùng** (Ubuntu 24.04+): chuột phải widget hoặc ⚙ → tick **Hiện trạng thái server trên thanh trên cùng** → OK (thanh nháy khoảng 1 giây). Phiên Wayland: đăng xuất rồi đăng nhập lại 1 lần.
- Máy ARM: lần đầu chạy `python3 ServerMonitorWidget` trong Terminal, sau đó mở từ menu ứng dụng.
