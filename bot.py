#!/usr/bin/env python3
import os
import re
import sys
import time
import signal
import threading
import subprocess
from collections import deque
from pathlib import Path

import requests
from flask import Flask, jsonify

BASE_DIR = Path(__file__).resolve().parent
QUEST_SCRIPT = BASE_DIR / "main.py"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
TELEGRAM_USER_ID = os.getenv("TELEGRAM_USER_ID", "").strip()
AUTO_START = os.getenv("AUTO_START", "true").strip().lower() in {"1", "true", "yes", "on"}

TG_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}" if TELEGRAM_BOT_TOKEN else ""
ANSI_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")

app = Flask(__name__)
started_at = time.time()
quest_process = None
quest_lock = threading.RLock()
logs = deque(maxlen=250)
last_update_id = None
shutdown_event = threading.Event()


def now_text():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def clean_line(text: str) -> str:
    text = ANSI_RE.sub("", text or "").rstrip()
    # Defense-in-depth: never allow the configured Discord token into Telegram/log output.
    if DISCORD_TOKEN:
        text = text.replace(DISCORD_TOKEN, "[REDACTED_DISCORD_TOKEN]")
    if TELEGRAM_BOT_TOKEN:
        text = text.replace(TELEGRAM_BOT_TOKEN, "[REDACTED_TELEGRAM_TOKEN]")
    return text


def add_log(text: str):
    text = clean_line(text)
    if text:
        logs.append(f"[{time.strftime('%H:%M:%S')}] {text}")
        print(text, flush=True)


def tg_call(method: str, payload=None, timeout=20):
    if not TG_API:
        return None
    try:
        r = requests.post(f"{TG_API}/{method}", json=payload or {}, timeout=timeout)
        if r.status_code != 200:
            add_log(f"Telegram {method} lỗi HTTP {r.status_code}")
            return None
        body = r.json()
        if not body.get("ok"):
            add_log(f"Telegram {method} trả về ok=false")
            return None
        return body.get("result")
    except Exception as exc:
        add_log(f"Telegram {method} exception: {type(exc).__name__}: {exc}")
        return None


def send_message(chat_id, text: str, keyboard=False):
    payload = {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
    }
    if keyboard:
        payload["reply_markup"] = {
            "inline_keyboard": [
                [
                    {"text": "▶️ Chạy", "callback_data": "run"},
                    {"text": "⏹ Dừng", "callback_data": "stop"},
                ],
                [
                    {"text": "📊 Trạng thái", "callback_data": "status"},
                    {"text": "📜 Log", "callback_data": "logs"},
                ],
            ]
        }
    return tg_call("sendMessage", payload)


def answer_callback(callback_id, text=""):
    return tg_call("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": text[:180],
    })


def authorized(user_id) -> bool:
    return bool(TELEGRAM_USER_ID) and str(user_id) == TELEGRAM_USER_ID


def process_running() -> bool:
    global quest_process
    with quest_lock:
        return quest_process is not None and quest_process.poll() is None


def reader_worker(proc: subprocess.Popen):
    global quest_process
    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                add_log(line)
    except Exception as exc:
        add_log(f"Lỗi đọc log Quest: {type(exc).__name__}: {exc}")
    finally:
        try:
            code = proc.wait(timeout=2)
        except Exception:
            code = proc.poll()
        add_log(f"Quest process đã kết thúc (exit={code})")
        with quest_lock:
            if quest_process is proc:
                quest_process = None
        if TELEGRAM_USER_ID:
            send_message(TELEGRAM_USER_ID, f"ℹ️ Quest process đã dừng (exit={code}).", keyboard=True)


def start_quest():
    global quest_process
    with quest_lock:
        if process_running():
            return False, "Quest đang chạy rồi."
        if not QUEST_SCRIPT.exists():
            return False, "Không tìm thấy main.py. Hãy đặt main.py gốc của repo vào cùng thư mục bot.py."
        if not DISCORD_TOKEN:
            return False, "Render chưa có biến DISCORD_TOKEN."
        # If a .token file somehow gets committed, do not silently use it.
        token_file = BASE_DIR / ".token"
        if token_file.exists():
            return False, "Phát hiện file .token. Hãy xóa file này khỏi repo và dùng DISCORD_TOKEN trên Render."

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"

        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(QUEST_SCRIPT)],
                cwd=str(BASE_DIR),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
            quest_process = proc

            # main.py gốc sẽ hỏi token qua input() nếu không có argv/.token.
            # Gửi token qua stdin: token không xuất hiện trong command line và không được ghi ra file.
            if proc.stdin is not None:
                proc.stdin.write(DISCORD_TOKEN + "\n")
                proc.stdin.flush()
                proc.stdin.close()

            threading.Thread(target=reader_worker, args=(proc,), daemon=True).start()
            add_log(f"Đã khởi động Quest process PID={proc.pid}")
            return True, "Đã khởi động Quest."
        except Exception as exc:
            quest_process = None
            add_log(f"Không thể chạy Quest: {type(exc).__name__}: {exc}")
            return False, f"Không thể chạy Quest: {type(exc).__name__}"


def stop_quest():
    global quest_process
    with quest_lock:
        proc = quest_process
        if proc is None or proc.poll() is not None:
            quest_process = None
            return False, "Quest hiện không chạy."

        add_log(f"Đang dừng Quest process PID={proc.pid}")
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            add_log("Quest chưa dừng sau 8 giây, buộc kill.")
            proc.kill()
        except Exception as exc:
            add_log(f"Lỗi khi dừng Quest: {type(exc).__name__}: {exc}")
            return False, f"Lỗi khi dừng: {type(exc).__name__}"
        finally:
            if proc.poll() is not None:
                quest_process = None
        return True, "Đã dừng Quest."


def status_text():
    state = "🟢 ĐANG CHẠY" if process_running() else "⚪ ĐANG DỪNG"
    uptime = int(time.time() - started_at)
    h, rem = divmod(uptime, 3600)
    m, s = divmod(rem, 60)
    return (
        "🤖 Discord Quest Controller\n\n"
        f"Quest: {state}\n"
        f"Render service uptime: {h}h {m}m {s}s\n"
        f"Auto start: {'BẬT' if AUTO_START else 'TẮT'}\n"
        f"main.py: {'OK' if QUEST_SCRIPT.exists() else 'THIẾU'}"
    )


def logs_text():
    if not logs:
        return "📜 Chưa có log."
    recent = list(logs)[-25:]
    body = "\n".join(recent)
    if len(body) > 3600:
        body = body[-3600:]
    return "📜 Log gần nhất:\n\n" + body


def show_menu(chat_id, prefix=""):
    text = (prefix + "\n\n" if prefix else "") + status_text()
    send_message(chat_id, text, keyboard=True)


def handle_action(chat_id, user_id, action, callback_id=None):
    if action == "id":
        send_message(chat_id, f"Telegram User ID của bạn: {user_id}")
        return

    if not authorized(user_id):
        send_message(chat_id, "⛔ Bạn không có quyền điều khiển bot này.")
        return

    if action in {"start", "menu"}:
        show_menu(chat_id)
    elif action == "run":
        ok, msg = start_quest()
        show_menu(chat_id, ("✅ " if ok else "ℹ️ ") + msg)
    elif action == "stop":
        ok, msg = stop_quest()
        show_menu(chat_id, ("✅ " if ok else "ℹ️ ") + msg)
    elif action == "status":
        show_menu(chat_id)
    elif action == "logs":
        send_message(chat_id, logs_text(), keyboard=True)
    else:
        show_menu(chat_id, "Lệnh hỗ trợ: /run /stop /status /logs /id")

    if callback_id:
        answer_callback(callback_id, "Đã xử lý")


def polling_worker():
    global last_update_id
    if not TELEGRAM_BOT_TOKEN:
        add_log("Thiếu TELEGRAM_BOT_TOKEN - Telegram polling không chạy.")
        return

    add_log("Telegram polling đã khởi động.")
    while not shutdown_event.is_set():
        payload = {
            "timeout": 25,
            "allowed_updates": ["message", "callback_query"],
        }
        if last_update_id is not None:
            payload["offset"] = last_update_id + 1

        try:
            r = requests.get(f"{TG_API}/getUpdates", params=payload, timeout=35)
            if r.status_code != 200:
                add_log(f"getUpdates HTTP {r.status_code}; thử lại sau 5s")
                time.sleep(5)
                continue

            data = r.json()
            if not data.get("ok"):
                add_log("getUpdates ok=false; thử lại sau 5s")
                time.sleep(5)
                continue

            for update in data.get("result", []):
                last_update_id = update.get("update_id", last_update_id)

                if "message" in update:
                    message = update["message"]
                    chat_id = message.get("chat", {}).get("id")
                    user_id = message.get("from", {}).get("id")
                    text = (message.get("text") or "").strip()
                    if not chat_id or not user_id:
                        continue
                    cmd = text.split()[0].lower() if text else ""
                    actions = {
                        "/start": "start",
                        "/menu": "menu",
                        "/run": "run",
                        "/quest": "run",
                        "/stop": "stop",
                        "/status": "status",
                        "/logs": "logs",
                        "/log": "logs",
                        "/id": "id",
                        "/myid": "id",
                    }
                    handle_action(chat_id, user_id, actions.get(cmd, "menu"))

                elif "callback_query" in update:
                    cb = update["callback_query"]
                    callback_id = cb.get("id")
                    user_id = cb.get("from", {}).get("id")
                    message = cb.get("message", {})
                    chat_id = message.get("chat", {}).get("id")
                    action = (cb.get("data") or "").strip().lower()
                    if chat_id and user_id:
                        handle_action(chat_id, user_id, action, callback_id)

        except requests.exceptions.ReadTimeout:
            continue
        except Exception as exc:
            add_log(f"Polling lỗi: {type(exc).__name__}: {exc}")
            time.sleep(5)


@app.get("/")
def root():
    return "OK", 200


@app.get("/health")
def health():
    # Public endpoint for Render/UptimeRobot. Never expose tokens or private logs here.
    return jsonify({
        "ok": True,
        "service": "discord-quest-controller",
        "quest_running": process_running(),
        "uptime_seconds": int(time.time() - started_at),
    }), 200


def shutdown_handler(signum, frame):
    shutdown_event.set()
    try:
        stop_quest()
    finally:
        raise SystemExit(0)


def launch_background_threads():
    threading.Thread(target=polling_worker, daemon=True).start()

    if AUTO_START:
        def delayed_start():
            time.sleep(3)
            ok, msg = start_quest()
            add_log(f"AUTO_START: {msg}")
        threading.Thread(target=delayed_start, daemon=True).start()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)

    if not TELEGRAM_BOT_TOKEN:
        add_log("CẢNH BÁO: TELEGRAM_BOT_TOKEN chưa được cấu hình.")
    if not TELEGRAM_USER_ID:
        add_log("CẢNH BÁO: TELEGRAM_USER_ID chưa được cấu hình. Chỉ /id có thể dùng.")
    if not DISCORD_TOKEN:
        add_log("CẢNH BÁO: DISCORD_TOKEN chưa được cấu hình.")

    launch_background_threads()
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
