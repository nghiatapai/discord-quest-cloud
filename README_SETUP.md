# Discord Quest + Telegram + Render + UptimeRobot

Bộ khung này chạy `main.py` của repo Discord-Quest-Auto-Completer trên Render và điều khiển qua Telegram.

## Quan trọng về token

- KHÔNG ghi Discord token hoặc Telegram bot token vào code/GitHub.
- Token chỉ đặt trong Render > Environment.
- `bot.py` đưa Discord token vào `main.py` qua stdin. Token không nằm trong command line và không ghi vào `.token`.
- Repo nên để Private.
- Nếu token từng bị commit hoặc gửi công khai, hãy đổi/thu hồi token trước khi deploy.

## 1. Chuẩn bị repo GitHub

Tạo một repo mới (khuyên dùng Private) và đặt các file sau ở thư mục gốc:

- `bot.py`
- `requirements.txt`
- `render.yaml`
- `.gitignore`
- `README_SETUP.md`
- `main.py`  <-- dùng đúng file `main.py` của Discord-Quest-Auto-Completer mà bạn đã test chạy được trên PC.

KHÔNG upload `.token`.

## 2. Tạo bot Telegram

1. Mở Telegram > `@BotFather`.
2. Gõ `/newbot` và làm theo hướng dẫn.
3. BotFather trả về token dạng `123456:ABC...`.
4. Giữ token này bí mật.
5. Lấy Telegram User ID của chính bạn (có thể dùng một bot tra ID hoặc API Telegram). User ID là một dãy số, ví dụ `123456789`.

## 3. Deploy bằng Render Blueprint

1. Đăng nhập Render.
2. New > Blueprint.
3. Kết nối repo GitHub vừa tạo.
4. Render đọc `render.yaml`.
5. Khi được hỏi secret, nhập:

   - `DISCORD_TOKEN` = Discord token của bạn.
   - `TELEGRAM_BOT_TOKEN` = token từ BotFather.
   - `TELEGRAM_USER_ID` = ID Telegram của bạn.

6. Giữ `AUTO_START=true` nếu muốn Render vừa khởi động là `main.py` tự chạy.
7. Apply/Deploy.

Sau khi deploy thành công, Render cấp URL dạng:

`https://discord-quest-telegram-xxxx.onrender.com`

Mở:

`https://discord-quest-telegram-xxxx.onrender.com/health`

Nếu thấy JSON có `"ok": true` là web service đã chạy.

## 4. Telegram commands

- `/start` hoặc `/menu` - hiện bảng điều khiển.
- `/run` hoặc `/quest` - chạy `main.py`.
- `/stop` - dừng tiến trình Quest.
- `/status` - xem trạng thái.
- `/logs` - xem 25 dòng log gần nhất.
- `/id` - xem Telegram User ID của tài khoản đang chat.

Bot chỉ cho `TELEGRAM_USER_ID` đã cấu hình điều khiển. `/id` không cấp quyền điều khiển.

## 5. UptimeRobot

1. Đăng nhập UptimeRobot.
2. Add New Monitor.
3. Monitor Type: HTTP(s).
4. URL:

   `https://TEN-SERVICE-CUA-BAN.onrender.com/health`

5. Monitoring interval: 5 minutes (Free).
6. Save.

Mục tiêu là tạo inbound HTTP traffic đều đặn tới `/health` để Render Free không đạt ngưỡng idle 15 phút.

## 6. Nếu bot không chạy

### Render báo thiếu `main.py`
Bạn chưa upload file `main.py` gốc vào repo.

### Telegram không trả lời
Kiểm tra `TELEGRAM_BOT_TOKEN` và xem Render Logs.

### Telegram trả lời "không có quyền"
`TELEGRAM_USER_ID` đang sai. Gõ `/id` để lấy ID đang chat rồi sửa Environment trên Render và redeploy.

### Quest không chạy
Kiểm tra `/logs` và Render Logs. Đảm bảo `DISCORD_TOKEN` còn hợp lệ và `main.py` chính là bản bạn đã test chạy trên PC.

## 7. Giới hạn cần biết

Render Free không có SLA và Render có thể restart free service bất kỳ lúc nào. UptimeRobot giúp tránh sleep do idle, nhưng không biến Free thành dịch vụ đảm bảo 100% uptime. Render Free cũng có giới hạn 750 instance-hours/workspace/tháng.

Ngoài ra, việc tự động hóa tài khoản/Quest có thể chịu các giới hạn hoặc điều khoản của nền tảng mà script truy cập.
