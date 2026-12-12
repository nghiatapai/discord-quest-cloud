#!/usr/bin/env python3
"""Discord Quest controller: Telegram + Render.

Tính năng:
- /run /stop /status /logs /mode /claim (như bản cũ)
- /quests: xem tiến độ quest (có nút Làm mới)
- Watcher: báo quest mới, quest sắp hết hạn, nhắc nhận thưởng mỗi sáng
- Tự chạy lại main.py khi crash (backoff 30s / 60s / 300s)
- Báo khi Discord token hết hạn; gửi token mới thẳng qua Telegram (/token ...)
"""
import base64
import json
import logging
import os
import re
import sys
import time
import signal
import threading
import subprocess
from collections import deque
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from flask import Flask, jsonify

BASE_DIR = Path(__file__).resolve().parent
QUEST_SCRIPT = BASE_DIR / "main.py"
VN_TZ = timezone(timedelta(hours=7))


def env_bool(name, default):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name, default, minimum=None):
    try:
        value = int(os.getenv(name, str(default)).strip())
    except Exception:
        value = default
    if minimum is not None:
        value = max(minimum, value)
    return value


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()  # có thể đổi lúc chạy qua /token
TELEGRAM_USER_ID = os.getenv("TELEGRAM_USER_ID", "").strip()

AUTO_START = env_bool("AUTO_START", True)
AUTO_CLAIM_ORBS = env_bool("AUTO_CLAIM_ORBS", False)
CLAIM_CHECK_INTERVAL = env_int("CLAIM_CHECK_INTERVAL", 60, 30)

# Watcher: báo quest mới / sắp hết hạn / nhắc nhận thưởng
WATCH_INTERVAL = env_int("WATCH_INTERVAL", 300, 60)
EXPIRE_WARN_HOURS = env_int("EXPIRE_WARN_HOURS", 24, 0)  # 0 = tắt
REMIND_HOUR = env_int("REMIND_HOUR", 9)  # giờ VN; -1 = tắt

# Tự chạy lại main.py khi crash
AUTO_RESTART = env_bool("AUTO_RESTART", True)
RESTART_BACKOFFS = [30, 60, 300]

# (Tuỳ chọn) lưu token mới vào Environment của Render để sống qua restart
RENDER_API_KEY = os.getenv("RENDER_API_KEY", "").strip()
RENDER_SERVICE_ID = os.getenv("RENDER_SERVICE_ID", "").strip()

VALID_QUEST_MODES = {"all", "orbs", "orb_700", "orb_200"}
QUEST_MODE_LABELS = {
    "all": "🌐 Tất cả nhiệm vụ",
    "orbs": "💎 Tất cả nhiệm vụ Orb",
    "orb_700": "💎 Chỉ nhiệm vụ 700 Orb",
    "orb_200": "💎 Chỉ nhiệm vụ 200 Orb",
}

quest_mode = os.getenv("QUEST_MODE", "all").strip().lower()
if quest_mode not in VALID_QUEST_MODES:
    quest_mode = "all"

DISCORD_API_BASE = os.getenv("DISCORD_API_BASE", "https://discord.com/api/v9").rstrip("/")
TG_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}" if TELEGRAM_BOT_TOKEN else ""

ANSI_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{20,}")

app = Flask(__name__)


class _HideHealthRequests(logging.Filter):
    """Ẩn log GET /health / GET / từ Render/UptimeRobot."""

    def filter(self, record):
        msg = record.getMessage()
        return "GET /health " not in msg and '"GET / ' not in msg


logging.getLogger("werkzeug").addFilter(_HideHealthRequests())

started_at = time.time()
quest_process = None
quest_lock = threading.RLock()
claim_lock = threading.Lock()
token_lock = threading.Lock()
logs = deque(maxlen=300)
last_update_id = None
shutdown_event = threading.Event()
claim_notice_cache = {}
last_claim_summary = "Chưa kiểm tra"
client_build_cache = None

# Token
token_state = "ok" if DISCORD_TOKEN else "missing"  # ok | invalid | missing
KNOWN_TOKENS = {DISCORD_TOKEN} if DISCORD_TOKEN else set()
last_account_id = None

# Restart / watcher state
intentional_stop = set()
restart_failures = 0
restart_gen = 0
seen_quest_ids = None
notice_keys = set()
last_remind_date = None
_quest_cache = {"t": 0.0, "data": None}


def now_text():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def clean_line(text: str) -> str:
    text = ANSI_RE.sub("", text or "").rstrip()
    for tok in list(KNOWN_TOKENS):
        if tok:
            text = text.replace(tok, "[REDACTED_DISCORD_TOKEN]")
    if TELEGRAM_BOT_TOKEN:
        text = text.replace(TELEGRAM_BOT_TOKEN, "[REDACTED_TELEGRAM_TOKEN]")
    if RENDER_API_KEY:
        text = text.replace(RENDER_API_KEY, "[REDACTED_RENDER_KEY]")
    return text


def add_log(text: str):
    text = clean_line(text)
    if text:
        logs.append(f"[{time.strftime('%H:%M:%S')}] {text}")
        print(text, flush=True)


# ---------------------------------------------------------------- Telegram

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
        add_log(f"Telegram {method} exception: {type(exc).__name__}")
        return None


def main_keyboard():
    return {
        "inline_keyboard": [
            [
                {"text": "▶️ Chạy", "callback_data": "run"},
                {"text": "⏹ Dừng", "callback_data": "stop"},
            ],
            [
                {"text": "📈 Tiến độ", "callback_data": "quests"},
                {"text": "📊 Trạng thái", "callback_data": "status"},
            ],
            [
                {"text": "🎯 Chọn nhiệm vụ", "callback_data": "mode_menu"},
                {"text": "💎 Nhận Orb", "callback_data": "claim"},
            ],
            [
                {"text": "🔑 Đổi token", "callback_data": "token_help"},
                {"text": "📜 Log", "callback_data": "logs"},
            ],
        ]
    }


def send_message(chat_id, text: str, keyboard=False):
    payload = {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
    }
    if keyboard:
        payload["reply_markup"] = main_keyboard()
    return tg_call("sendMessage", payload)


def edit_message(chat_id, message_id, text: str, markup=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
    }
    if markup:
        payload["reply_markup"] = markup
    return tg_call("editMessageText", payload)


def answer_callback(callback_id, text=""):
    return tg_call("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": text[:180],
    })


def notify(text: str, keyboard=True):
    if TELEGRAM_USER_ID:
        return send_message(TELEGRAM_USER_ID, text, keyboard=keyboard)
    return None


def notify_once(key: str, text: str):
    if key in notice_keys:
        return
    notice_keys.add(key)
    notify(text)


def quest_mode_label(mode=None):
    value = mode or quest_mode
    return QUEST_MODE_LABELS.get(value, QUEST_MODE_LABELS["all"])


def send_mode_menu(chat_id, prefix=""):
    text = (prefix + "\n\n" if prefix else "") + (
        "🎯 CHỌN LOẠI NHIỆM VỤ\n\n"
        f"Hiện tại: {quest_mode_label()}\n\n"
        "• 700 Orb: chỉ nhận/làm Quest có mốc 700 Orb\n"
        "• 200 Orb: chỉ nhận/làm Quest có mốc 200 Orb\n"
        "• Tất cả Orb: mọi Quest có thưởng Orb\n"
        "• Tất cả: mọi Quest mà main.py hỗ trợ"
    )

    def mark(mode, label):
        return ("✅ " if quest_mode == mode else "") + label

    payload = {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": mark("orb_700", "💎 Chỉ 700 Orb"), "callback_data": "mode_orb_700"},
                    {"text": mark("orb_200", "💎 Chỉ 200 Orb"), "callback_data": "mode_orb_200"},
                ],
                [
                    {"text": mark("orbs", "💎 Tất cả Orb"), "callback_data": "mode_orbs"},
                    {"text": mark("all", "🌐 Tất cả"), "callback_data": "mode_all"},
                ],
                [
                    {"text": "↩️ Menu chính", "callback_data": "menu"},
                ],
            ]
        },
    }
    return tg_call("sendMessage", payload)


def authorized(user_id) -> bool:
    return bool(TELEGRAM_USER_ID) and str(user_id) == TELEGRAM_USER_ID


def process_running() -> bool:
    global quest_process
    with quest_lock:
        return quest_process is not None and quest_process.poll() is None


# ---------------------------------------------------------------- Quest helpers

def _g(obj, *keys, default=None):
    if not isinstance(obj, dict):
        return default
    for key in keys:
        if key in obj:
            return obj[key]
    return default


def _to_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def quest_id(quest: dict) -> str:
    return str(_g(quest, "id") or "")


def quest_name(quest: dict) -> str:
    cfg = _g(quest, "config", default={}) or {}
    messages = _g(cfg, "messages", default={}) or {}
    app_info = _g(cfg, "application", default={}) or {}
    return str(
        _g(messages, "quest_name", "questName")
        or _g(app_info, "name")
        or _g(cfg, "name")
        or _g(quest, "id")
        or "Quest"
    )


def orb_reward_amount(quest: dict):
    cfg = _g(quest, "config", default={}) or {}
    rewards_cfg = _g(cfg, "rewards_config", "rewardsConfig", default={}) or {}
    rewards = _g(rewards_cfg, "rewards", default=[]) or []

    base = 0
    premium = 0
    has_orb = False
    for reward in rewards:
        if not isinstance(reward, dict):
            continue
        rtype = _g(reward, "type")
        orb = _to_int(_g(reward, "orb_quantity", "orbQuantity", default=0) or 0)
        porb = _to_int(_g(reward, "premium_orb_quantity", "premiumOrbQuantity", default=0) or 0)
        if rtype == 4 or orb > 0 or porb > 0:
            has_orb = True
        base += orb
        premium += porb
    return has_orb, base, premium


def _status(quest: dict) -> dict:
    return _g(quest, "user_status", "userStatus", default={}) or {}


def quest_completed_unclaimed(quest: dict) -> bool:
    st = _status(quest)
    return bool(_g(st, "completed_at", "completedAt")) and not bool(_g(st, "claimed_at", "claimedAt"))


def quest_is_completed(quest: dict) -> bool:
    return bool(_g(_status(quest), "completed_at", "completedAt"))


def quest_is_enrolled(quest: dict) -> bool:
    return bool(_g(_status(quest), "enrolled_at", "enrolledAt"))


def quest_progress(quest: dict):
    """Trả về (task_type, đã_làm, mục_tiêu) tính theo đơn vị của Discord (thường là giây)."""
    cfg = _g(quest, "config", default={}) or {}
    tc = _g(cfg, "task_config_v2", "taskConfigV2", "task_config", "taskConfig", default={}) or {}
    tasks = _g(tc, "tasks", default={}) or {}
    prog = _g(_status(quest), "progress", default={}) or {}
    for task_type, task in tasks.items():
        target = _to_int(_g(task, "target"))
        done = _to_int(_g(_g(prog, task_type, default={}) or {}, "value"))
        return task_type, done, target
    return None, 0, 0


def seconds_until_expiry(quest: dict):
    cfg = _g(quest, "config", default={}) or {}
    raw = _g(cfg, "expires_at", "expiresAt")
    if not raw:
        return None
    try:
        text = re.sub(r"\.\d+", "", str(raw)).replace("Z", "+00:00")
        exp = datetime.fromisoformat(text)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return (exp - datetime.now(timezone.utc)).total_seconds()
    except Exception:
        return None


def human_left(secs):
    if secs is None:
        return ""
    if secs <= 0:
        return "đã hết hạn"
    days, rem = divmod(int(secs), 86400)
    hours, rem = divmod(rem, 3600)
    if days:
        return f"còn {days}d{hours}h"
    if hours:
        return f"còn {hours}h{rem // 60:02d}m"
    return f"còn {rem // 60}m"


def fmt_secs(value):
    minutes, seconds = divmod(max(int(value), 0), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{seconds:02d}s"


def progress_bar(done, target, width=10):
    ratio = 0 if target <= 0 else min(done / target, 1)
    filled = round(ratio * width)
    return "█" * filled + "░" * (width - filled), int(ratio * 100)


def reward_text(quest: dict) -> str:
    has_orb, base, _ = orb_reward_amount(quest)
    return f"💎{base}" if has_orb and base else ""


def quests_text(quests=None, err=None):
    if quests is None:
        quests, err = get_quests_cached()
    if err:
        return f"⚠️ Không lấy được quest: {err}"
    quests = [q for q in (quests or []) if isinstance(q, dict)]
    if not quests:
        return "📭 Hiện không có quest nào."

    rows = []
    for q in quests:
        st = _status(q)
        _, done, target = quest_progress(q)
        bar, pct = progress_bar(done, target)

        if _g(st, "claimed_at", "claimedAt"):
            icon, order = "🎁", 3
        elif _g(st, "completed_at", "completedAt"):
            icon, order = "✅", 0
            pct = 100
            bar, _ = progress_bar(1, 1)
        elif _g(st, "enrolled_at", "enrolledAt"):
            icon, order = "⏳", 1
        else:
            icon, order = "🆕", 2

        extras = []
        reward = reward_text(q)
        if reward:
            extras.append(reward)
        if icon == "⏳" and target:
            extras.append(f"ETA {fmt_secs(target - done)}")
        left = human_left(seconds_until_expiry(q))
        if left and icon != "🎁":
            extras.append(left)

        amount = f"({fmt_secs(done)}/{fmt_secs(target)})" if target else ""
        line = f"{icon} {quest_name(q)}\n   {bar} {pct}% {amount}"
        if extras:
            line += "\n   " + " | ".join(extras)
        rows.append((order, line))

    rows.sort(key=lambda x: x[0])
    header = (
        "📈 TIẾN ĐỘ QUEST\n"
        "✅ chờ nhận  ⏳ đang làm  🆕 chưa nhận  🎁 đã nhận\n"
        f"Cập nhật: {datetime.now(VN_TZ).strftime('%H:%M:%S')}\n\n"
    )
    body = "\n\n".join(r[1] for r in rows)
    text = header + body
    if len(text) > 3900:
        text = text[:3880] + "\n…(còn nữa)"
    return text


def quests_keyboard():
    return {
        "inline_keyboard": [[
            {"text": "🔄 Làm mới", "callback_data": "quests"},
            {"text": "↩️ Menu", "callback_data": "menu"},
        ]]
    }


def send_quests(chat_id, message_id=None):
    text = quests_text()
    if message_id:
        if edit_message(chat_id, message_id, text, quests_keyboard()) is not None:
            return
    tg_call("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
        "reply_markup": quests_keyboard(),
    })


# ---------------------------------------------------------------- Discord

def fetch_discord_build_number():
    global client_build_cache
    if client_build_cache:
        return client_build_cache

    override = os.getenv("DISCORD_CLIENT_BUILD_NUMBER", "").strip()
    if override.isdigit():
        client_build_cache = int(override)
        return client_build_cache

    browser_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
    )
    try:
        page = requests.get("https://discord.com/app", headers={"User-Agent": browser_ua}, timeout=15)
        page.raise_for_status()
        assets = re.findall(r'src=["\']([^"\']+\.js)["\']', page.text)
        for asset in reversed(assets[-12:]):
            if asset.startswith("/"):
                asset_url = "https://discord.com" + asset
            elif asset.startswith("http"):
                asset_url = asset
            else:
                asset_url = "https://discord.com/" + asset.lstrip("/")
            try:
                js = requests.get(asset_url, headers={"User-Agent": browser_ua}, timeout=12).text
            except Exception:
                continue
            patterns = [
                r'Build Number:\s*(\d{5,})',
                r'buildNumber["\']?\s*[:,=]\s*["\']?(\d{5,})',
                r'["\']buildNumber["\']\s*,\s*["\']?(\d{5,})',
            ]
            for pattern in patterns:
                m = re.search(pattern, js)
                if m:
                    client_build_cache = int(m.group(1))
                    add_log(f"Discord client build: {client_build_cache}")
                    return client_build_cache
    except Exception as exc:
        add_log(f"Không lấy được Discord client build: {type(exc).__name__}")
    return None


def discord_headers(token=None):
    # Token chỉ nằm trong header Authorization; không log dict này.
    token = DISCORD_TOKEN if token is None else token
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "discord/1.0.9213 Chrome/138.0.7204.243 Electron/37.6.0 Safari/537.36"
    )
    headers = {
        "Authorization": token,
        "Content-Type": "application/json",
        "Accept": "*/*",
        "User-Agent": ua,
        "X-Discord-Locale": "en-US",
        "X-Discord-Timezone": "Asia/Ho_Chi_Minh",
        "Origin": "https://discord.com",
        "Referer": "https://discord.com/quests",
    }
    build_number = fetch_discord_build_number()
    if build_number:
        super_props = {
            "os": "Windows",
            "browser": "Discord Client",
            "release_channel": "stable",
            "client_version": "1.0.9213",
            "os_version": "10.0.19045",
            "os_arch": "x64",
            "app_arch": "x64",
            "system_locale": "en-US",
            "browser_user_agent": ua,
            "browser_version": "37.6.0",
            "client_build_number": build_number,
            "native_build_number": 0,
            "client_event_source": None,
            "has_client_mods": False,
        }
        headers["X-Super-Properties"] = base64.b64encode(
            json.dumps(super_props, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
    return headers


def discord_request(method: str, path: str, payload=None, timeout=25, token=None):
    url = f"{DISCORD_API_BASE}{path}"
    headers = discord_headers(token)
    try:
        r = requests.request(method, url, headers=headers, json=payload, timeout=timeout)
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"

    body = None
    if r.content:
        try:
            body = r.json()
        except Exception:
            body = None
    return r, body, None


def check_token(token, retries=3):
    """Trả về ('valid', user_dict) | ('invalid', None) | ('unknown', lý do).

    Khi Discord trả 429 (rate limit) thì chờ rồi thử lại tối đa `retries` lần.
    """
    r = body = None
    for attempt in range(retries + 1):
        r, body, err = discord_request("GET", "/users/@me", token=token)
        if err:
            return "unknown", err
        if r is None:
            return "unknown", "Không có phản hồi từ Discord"
        if r.status_code == 429 and attempt < retries:
            wait = 3.0
            try:
                raw = _g(body, "retry_after", default=None) or r.headers.get("Retry-After") or 3
                wait = float(raw)
            except Exception:
                wait = 3.0
            wait = min(max(wait, 1.0), 20.0)
            add_log(f"check_token bị 429, chờ {wait:.0f}s rồi thử lại ({attempt + 1}/{retries})")
            time.sleep(wait)
            continue
        break
    if r.status_code == 200 and isinstance(body, dict):
        return "valid", body
    if r.status_code == 401:
        return "invalid", None
    return "unknown", f"HTTP {r.status_code}"


def fetch_current_quests():
    if not DISCORD_TOKEN:
        return None, "Chưa có Discord token"
    r, body, err = discord_request("GET", "/quests/@me")
    if err:
        return None, err
    if r is None:
        return None, "Không có phản hồi từ Discord"
    if r.status_code == 401:
        on_token_invalid("API quests trả về 401")
        return None, "Token hết hạn (HTTP 401)"
    if r.status_code != 200:
        msg = ""
        if isinstance(body, dict):
            msg = str(_g(body, "message", default=""))
        return None, f"HTTP {r.status_code}{(': ' + msg) if msg else ''}"

    if isinstance(body, dict):
        quests = _g(body, "quests", default=[])
    elif isinstance(body, list):
        quests = body
    else:
        quests = []
    return quests or [], None


def get_quests_cached(ttl=10):
    now = time.time()
    if _quest_cache["data"] is not None and now - _quest_cache["t"] < ttl:
        return _quest_cache["data"]
    result = fetch_current_quests()
    _quest_cache["t"] = now
    _quest_cache["data"] = result
    return result


# ---------------------------------------------------------------- Token

TOKEN_HELP = (
    "🔑 ĐỔI DISCORD TOKEN\n\n"
    "Gửi token mới cho bot theo 1 trong 2 cách:\n"
    "• /token <token>\n"
    "• hoặc dán thẳng token vào chat\n"
    "• /token force <token>: bỏ qua bước kiểm tra, dùng khi Discord đang báo 429\n\n"
    "Bot sẽ xoá tin nhắn chứa token ngay, kiểm tra token với Discord, "
    "rồi tự khởi động lại Quest bằng token mới."
)


def on_token_invalid(reason=""):
    global token_state
    with token_lock:
        if token_state == "invalid":
            return
        token_state = "invalid"
    add_log(f"Token Discord không hợp lệ: {reason}")
    try:
        stop_quest()
    except Exception:
        pass
    notify(
        "🔑 Discord token đã hết hạn hoặc không hợp lệ.\n"
        "Quest đã được dừng.\n\n"
        "Gửi token mới bằng: /token <token>\n"
        "(hoặc dán thẳng token vào chat, bot sẽ tự xoá tin nhắn).",
        keyboard=False,
    )


def persist_token_to_render(token):
    if not (RENDER_API_KEY and RENDER_SERVICE_ID):
        return None, "token chỉ lưu trong bộ nhớ (chưa cấu hình RENDER_API_KEY / RENDER_SERVICE_ID)"
    try:
        r = requests.put(
            f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars/DISCORD_TOKEN",
            headers={
                "Authorization": f"Bearer {RENDER_API_KEY}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={"value": token},
            timeout=20,
        )
        if r.status_code in (200, 201):
            return True, "đã lưu vào Environment của Render"
        return False, f"lưu vào Render thất bại (HTTP {r.status_code})"
    except Exception as exc:
        return False, f"lưu vào Render thất bại ({type(exc).__name__})"


def set_token_worker(chat_id, token, force=False):
    global DISCORD_TOKEN, token_state, last_account_id, seen_quest_ids
    if force:
        status, info = "unknown", "bỏ qua kiểm tra (force)"
    else:
        status, info = check_token(token)
    if status == "invalid":
        send_message(chat_id, "❌ Token không hợp lệ (Discord trả 401). Kiểm tra lại rồi gửi lại.", keyboard=True)
        return
    unverified = False
    if status == "unknown":
        # Token cũ còn ổn (chưa crash lần nào) và không ép -> giữ nguyên.
        if token_state == "ok" and restart_failures == 0 and not force:
            send_message(
                chat_id,
                f"⚠️ Chưa kiểm tra được token mới ({info}). Token hiện tại vẫn đang hoạt động nên bot giữ nguyên. "
                "Thử gửi lại sau ít phút.",
                keyboard=True,
            )
            return
        # Token cũ đã hỏng/chưa có: vẫn nhận token mới dù chưa xác minh được.
        unverified = True
        info = {}

    username = "chưa xác minh" if unverified else str(_g(info, "username", default="?"))
    account_id = str(_g(info, "id", default=""))

    with token_lock:
        DISCORD_TOKEN = token
        KNOWN_TOKENS.add(token)
        token_state = "ok"
    if last_account_id and account_id and account_id != last_account_id:
        seen_quest_ids = None  # tài khoản khác -> lập lại mốc quest
    last_account_id = account_id or last_account_id
    _quest_cache["data"] = None
    claim_notice_cache.clear()
    add_log(f"Đã đổi Discord token (tài khoản: {username})")

    persisted, persist_msg = persist_token_to_render(token)

    stop_quest()
    time.sleep(0.8)
    ok, msg = start_quest()

    if unverified:
        first_line = (
            "⚠️ Discord đang giới hạn tốc độ nên chưa xác minh được token. "
            "Bot vẫn dùng token này; nếu sai, bot sẽ báo lại."
        )
    else:
        first_line = f"✅ Token hợp lệ (tài khoản: {username})."
    lines = [
        first_line,
        ("✅ " if ok else "⚠️ ") + msg,
        ("💾 " if persisted else "ℹ️ ") + persist_msg + ".",
    ]
    if persisted is None:
        lines.append("Nếu Render restart, bot sẽ quay về token cũ trong Environment và báo lại để bạn gửi token mới.")
    send_message(chat_id, "\n".join(lines), keyboard=True)


def handle_token_message(chat_id, user_id, message_id, token, force=False):
    if not authorized(user_id):
        send_message(chat_id, "⛔ Bạn không có quyền điều khiển bot này.")
        return
    deleted = tg_call("deleteMessage", {"chat_id": chat_id, "message_id": message_id}) is not None
    note = "" if deleted else "\n⚠️ Bot không xoá được tin nhắn chứa token, hãy tự xoá nó khỏi chat."
    send_message(chat_id, "🔑 Đang kiểm tra token..." + note)
    threading.Thread(target=set_token_worker, args=(chat_id, token, force), daemon=True).start()


def extract_token(text: str, from_command=False):
    text = (text or "").strip()
    if from_command:
        arg = text.strip().strip("\"'`")
        if len(arg) >= 30 and not any(ch.isspace() for ch in arg):
            return arg
        return None
    m = TOKEN_RE.search(text)
    return m.group(0) if m else None


# ---------------------------------------------------------------- Claim Orb

def _captcha_required(body) -> bool:
    if not isinstance(body, dict):
        return False
    if any(k in body for k in ("captcha_key", "captcha_sitekey", "captcha_rqtoken", "captcha_rqdata")):
        return True
    try:
        return "captcha" in json.dumps(body).lower()
    except Exception:
        return False


def claim_single_orb_quest(quest: dict):
    qid = quest_id(quest)
    if not qid:
        return "error", "Quest không có ID", None

    traffic = _g(quest, "traffic_metadata_sealed", "trafficMetadataSealed")
    cfg = _g(quest, "config", default={}) or {}
    rewards_cfg = _g(cfg, "rewards_config", "rewardsConfig", default={}) or {}
    platforms = _g(rewards_cfg, "platforms", default=[]) or []
    platform = 0
    if platforms:
        platform = _to_int(platforms[0])

    payload = {
        "platform": platform,
        "location": 11,
        "is_targeted": False,
        "metadata_sealed": None,
        "traffic_metadata_sealed": traffic,
    }

    r, body, err = discord_request("POST", f"/quests/{qid}/claim-reward", payload)
    if err:
        return "error", err, body
    if r is None:
        return "error", "Không có phản hồi", body

    if r.status_code == 429:
        retry_after = 1.5
        if isinstance(body, dict):
            try:
                retry_after = float(_g(body, "retry_after", default=retry_after))
            except Exception:
                pass
        retry_after = min(max(retry_after, 0.5), 15.0)
        time.sleep(retry_after)
        r, body, err = discord_request("POST", f"/quests/{qid}/claim-reward", payload)
        if err:
            return "error", err, body
        if r is None:
            return "error", "Không có phản hồi sau retry", body

    if r.status_code in (200, 201, 204):
        return "claimed", "OK", body

    if _captcha_required(body):
        return "captcha", "Discord yêu cầu CAPTCHA", body

    msg = ""
    if isinstance(body, dict):
        msg = str(_g(body, "message", default=""))
        errors = _g(body, "errors")
        if errors and not msg:
            msg = str(errors)
    return "error", f"HTTP {r.status_code}{(': ' + msg) if msg else ''}", body


def claimed_orb_amount_from_status(quest: dict):
    val = _g(_status(quest), "orb_quantity_claimed", "orbQuantityClaimed")
    try:
        return int(val) if val is not None else None
    except Exception:
        return None


def notify_claim_once(key: str, text: str):
    previous = claim_notice_cache.get(key)
    if previous == text:
        return
    claim_notice_cache[key] = text
    notify(text)


def claim_orbs_once(notify_user=True):
    global last_claim_summary

    if not AUTO_CLAIM_ORBS and notify_user:
        last_claim_summary = "Auto claim đang tắt"
        return {"claimed": 0, "captcha": 0, "errors": 0, "found": 0, "message": last_claim_summary}

    if not claim_lock.acquire(blocking=False):
        return {"claimed": 0, "captcha": 0, "errors": 0, "found": 0, "message": "Đang có lượt claim khác chạy"}

    try:
        quests, err = fetch_current_quests()
        if err:
            last_claim_summary = f"Lỗi kiểm tra Orb: {err}"
            add_log(last_claim_summary)
            return {"claimed": 0, "captcha": 0, "errors": 1, "found": 0, "message": last_claim_summary}

        candidates = []
        for q in quests:
            if not isinstance(q, dict) or not quest_completed_unclaimed(q):
                continue
            has_orb, base_orb, premium_orb = orb_reward_amount(q)
            if has_orb:
                candidates.append((q, base_orb, premium_orb))

        if not candidates:
            last_claim_summary = "Không có Quest Orb đã hoàn thành đang chờ nhận"
            return {"claimed": 0, "captcha": 0, "errors": 0, "found": 0, "message": last_claim_summary}

        claimed = captcha = errors = 0
        for q, base_orb, premium_orb in candidates:
            qid = quest_id(q)
            name = quest_name(q)
            result, detail, body = claim_single_orb_quest(q)

            if result == "claimed":
                claimed += 1
                amount = None
                time.sleep(0.8)
                refreshed, _ = fetch_current_quests()
                if refreshed:
                    for rq in refreshed:
                        if quest_id(rq) == qid:
                            amount = claimed_orb_amount_from_status(rq)
                            break
                if amount is None:
                    amount = base_orb or None
                amount_text = f" +{amount} Orb" if amount else ""
                msg = f"✅ Đã tự nhận thưởng Orb: {name}{amount_text}"
                add_log(msg)
                if notify_user:
                    notify_claim_once(f"claimed:{qid}", msg)
            elif result == "captcha":
                captcha += 1
                msg = (
                    f"⚠️ {name}: Discord yêu cầu CAPTCHA khi nhận Orb. "
                    "Bot sẽ không vượt CAPTCHA; bạn cần mở Discord và bấm Claim Reward thủ công."
                )
                add_log(msg)
                if notify_user:
                    notify_claim_once(f"captcha:{qid}", msg)
            else:
                errors += 1
                add_log(f"Auto claim Orb lỗi [{name}]: {detail}")
            time.sleep(1.0)

        last_claim_summary = (
            f"Orb claim: {claimed} thành công, {captcha} CAPTCHA, {errors} lỗi "
            f"/ {len(candidates)} Quest chờ nhận"
        )
        return {
            "claimed": claimed,
            "captcha": captcha,
            "errors": errors,
            "found": len(candidates),
            "message": last_claim_summary,
        }
    finally:
        claim_lock.release()


def delayed_claim_after_completion():
    time.sleep(4)
    claim_orbs_once(notify_user=True)


# ---------------------------------------------------------------- Quest process

def cancel_pending_restart():
    global restart_gen
    restart_gen += 1


def _delayed_restart(delay, gen):
    if shutdown_event.wait(delay):
        return
    if gen != restart_gen or process_running():
        return
    ok, msg = start_quest(reset=False)
    add_log(f"AUTO_RESTART: {msg}")
    if not ok:
        notify(f"⚠️ Tự chạy lại thất bại: {msg}")


def schedule_restart(code, runtime):
    global restart_failures
    if token_state != "ok":
        return

    # Nếu lỗi do token thì báo token, không chạy lại vô ích.
    status, _ = check_token(DISCORD_TOKEN)
    if status == "invalid":
        on_token_invalid(f"main.py thoát (exit={code}) và token bị từ chối")
        return

    if not AUTO_RESTART:
        notify(f"ℹ️ Quest process đã dừng (exit={code}).")
        return

    if runtime > 600:
        restart_failures = 0

    if restart_failures >= len(RESTART_BACKOFFS):
        notify(
            f"🛑 Quest bị lỗi liên tục (exit={code}), bot đã ngừng tự chạy lại.\n"
            "Xem /logs rồi bấm ▶️ Chạy khi sẵn sàng."
        )
        return

    delay = RESTART_BACKOFFS[restart_failures]
    restart_failures += 1
    notify(
        f"⚠️ Quest dừng bất thường (exit={code}). "
        f"Tự chạy lại sau {delay}s (lần {restart_failures}/{len(RESTART_BACKOFFS)})."
    )
    gen = restart_gen
    threading.Thread(target=_delayed_restart, args=(delay, gen), daemon=True).start()


def reader_worker(proc: subprocess.Popen, started):
    global quest_process
    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                clean = clean_line(line)
                add_log(clean)
                low = clean.lower()
                # main.py in "Hoàn thành: ..." chỉ khi Discord xác nhận hoàn thành.
                if "hoàn thành:" in low or "hoan thanh:" in low:
                    notify(f"✅ Quest vừa hoàn thành\n\n{clean}")
                    if AUTO_CLAIM_ORBS:
                        threading.Thread(target=delayed_claim_after_completion, daemon=True).start()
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
            intentional = proc.pid in intentional_stop
            intentional_stop.discard(proc.pid)

        runtime = time.time() - started
        if intentional or shutdown_event.is_set():
            return
        if code == 0:
            notify("ℹ️ Quest process đã kết thúc (exit=0).")
        else:
            try:
                schedule_restart(code, runtime)
            except Exception as exc:
                add_log(f"schedule_restart lỗi: {type(exc).__name__}: {exc}")


def start_quest(reset=True):
    global quest_process, restart_failures
    with quest_lock:
        if process_running():
            return False, "Quest đang chạy rồi."
        if not QUEST_SCRIPT.exists():
            return False, "Không tìm thấy main.py. Hãy đặt main.py gốc của repo vào cùng thư mục bot.py."
        if not DISCORD_TOKEN or token_state == "missing":
            return False, "Chưa có Discord token. Gửi /token <token> cho bot."
        if token_state == "invalid":
            return False, "Discord token đã hết hạn. Gửi /token <token mới> cho bot."
        token_file = BASE_DIR / ".token"
        if token_file.exists():
            return False, "Phát hiện file .token. Hãy xóa file này khỏi repo và dùng DISCORD_TOKEN trên Render."

        if reset:
            restart_failures = 0
            cancel_pending_restart()

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        try:
            # main.py đọc DISCORD_TOKEN từ environment kế thừa.
            env["DISCORD_TOKEN"] = DISCORD_TOKEN
            env["QUEST_MODE"] = quest_mode
            proc = subprocess.Popen(
                [sys.executable, "-u", str(QUEST_SCRIPT)],
                cwd=str(BASE_DIR),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
            quest_process = proc
            threading.Thread(target=reader_worker, args=(proc, time.time()), daemon=True).start()
            add_log(f"Đã khởi động Quest process PID={proc.pid} | mode={quest_mode}")
            return True, f"Đã khởi động Quest – {quest_mode_label()}."
        except Exception as exc:
            quest_process = None
            add_log(f"Không thể chạy Quest: {type(exc).__name__}: {exc}")
            return False, f"Không thể chạy Quest: {type(exc).__name__}"


def stop_quest():
    global quest_process
    cancel_pending_restart()
    with quest_lock:
        proc = quest_process
        if proc is None or proc.poll() is not None:
            quest_process = None
            return False, "Quest hiện không chạy."

        intentional_stop.add(proc.pid)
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


# ---------------------------------------------------------------- Watcher

def watch_once():
    global seen_quest_ids, last_remind_date
    if token_state != "ok":
        return

    quests, err = fetch_current_quests()
    if err:
        add_log(f"Watcher: {err}")
        return
    quests = [q for q in quests if isinstance(q, dict)]

    # 1) Quest mới (lần đầu chỉ lập mốc, không báo)
    ids = {quest_id(q) for q in quests if quest_id(q)}
    if seen_quest_ids is None:
        seen_quest_ids = set(ids)
    else:
        for q in quests:
            qid = quest_id(q)
            if qid and qid not in seen_quest_ids:
                seen_quest_ids.add(qid)
                parts = [p for p in (reward_text(q), human_left(seconds_until_expiry(q))) if p]
                extra = (" | " + " | ".join(parts)) if parts else ""
                notify(f"🆕 Có quest mới: {quest_name(q)}{extra}")

    # 2) Quest đang làm nhưng sắp hết hạn
    if EXPIRE_WARN_HOURS > 0:
        for q in quests:
            qid = quest_id(q)
            if not qid or quest_is_completed(q) or not quest_is_enrolled(q):
                continue
            secs = seconds_until_expiry(q)
            if secs is not None and 0 < secs <= EXPIRE_WARN_HOURS * 3600:
                _, done, target = quest_progress(q)
                pct = int(min(done / target, 1) * 100) if target else 0
                notify_once(
                    f"expiring:{qid}",
                    f"⏰ Sắp hết hạn: {quest_name(q)} ({human_left(secs)}), mới xong {pct}%.",
                )

    # 3) Nhắc nhận thưởng mỗi sáng
    if 0 <= REMIND_HOUR <= 23:
        now = datetime.now(VN_TZ)
        today = now.strftime("%Y-%m-%d")
        if REMIND_HOUR <= now.hour < REMIND_HOUR + 3 and last_remind_date != today:
            last_remind_date = today
            pending = [q for q in quests if quest_completed_unclaimed(q)]
            if pending:
                names = "\n".join(f"• {quest_name(q)} {reward_text(q)}".rstrip() for q in pending)
                notify(f"🎁 Có {len(pending)} quest đã xong, đang chờ bạn bấm Claim:\n{names}")


def watcher_worker():
    add_log(f"Watcher đã bật; kiểm tra mỗi {WATCH_INTERVAL}s.")
    shutdown_event.wait(20)
    while not shutdown_event.is_set():
        try:
            watch_once()
        except Exception as exc:
            add_log(f"Watcher lỗi: {type(exc).__name__}: {exc}")
        shutdown_event.wait(WATCH_INTERVAL)


# ---------------------------------------------------------------- Telegram UI

def status_text():
    state = "🟢 ĐANG CHẠY" if process_running() else "⚪ ĐANG DỪNG"
    uptime = int(time.time() - started_at)
    h, rem = divmod(uptime, 3600)
    m, s = divmod(rem, 60)
    token_label = {
        "ok": "✅ hợp lệ",
        "invalid": "❌ hết hạn (gửi /token <token mới>)",
        "missing": "⚠️ chưa có (gửi /token <token>)",
    }.get(token_state, token_state)
    return (
        "🤖 Discord Quest Controller\n\n"
        f"Quest: {state}\n"
        f"Token Discord: {token_label}\n"
        f"Render service uptime: {h}h {m}m {s}s\n"
        f"Auto start: {'BẬT' if AUTO_START else 'TẮT'}\n"
        f"Tự chạy lại khi crash: {'BẬT' if AUTO_RESTART else 'TẮT'}\n"
        f"Chế độ làm: {quest_mode_label()}\n"
        f"Auto nhận Orb: {'BẬT' if AUTO_CLAIM_ORBS else 'TẮT'}\n"
        f"Orb: {last_claim_summary}\n"
        f"Theo dõi quest: mỗi {WATCH_INTERVAL}s\n"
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


def manual_claim_worker(chat_id):
    result = claim_orbs_once(notify_user=True)
    send_message(chat_id, "💎 " + result.get("message", "Đã kiểm tra Orb."), keyboard=True)


def change_mode_worker(chat_id, new_mode):
    global quest_mode
    if new_mode not in VALID_QUEST_MODES:
        send_mode_menu(chat_id, "⚠️ Chế độ không hợp lệ.")
        return

    old_mode = quest_mode
    if new_mode == old_mode:
        send_mode_menu(chat_id, "ℹ️ Chế độ này đang được sử dụng rồi.")
        return

    was_running = process_running()
    quest_mode = new_mode
    add_log(f"Đổi QUEST_MODE: {old_mode} -> {new_mode}")

    if was_running:
        stop_quest()
        time.sleep(0.8)
        ok, msg = start_quest()
        if ok:
            send_mode_menu(chat_id, f"✅ Đã đổi sang {quest_mode_label()} và khởi động lại Quest process.")
        else:
            send_mode_menu(chat_id, f"⚠️ Đã đổi sang {quest_mode_label()}, nhưng khởi động lại thất bại: {msg}")
    else:
        send_mode_menu(chat_id, f"✅ Đã chọn {quest_mode_label()}. Bấm ▶️ Chạy để bắt đầu.")


def handle_action(chat_id, user_id, action, callback_id=None, message_id=None):
    if action == "id":
        send_message(chat_id, f"Telegram User ID của bạn: {user_id}")
        return

    if not authorized(user_id):
        send_message(chat_id, "⛔ Bạn không có quyền điều khiển bot này.")
        if callback_id:
            answer_callback(callback_id, "Không có quyền")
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
    elif action == "quests":
        threading.Thread(target=send_quests, args=(chat_id, message_id), daemon=True).start()
    elif action == "token_help":
        send_message(chat_id, TOKEN_HELP)
    elif action == "mode_menu":
        send_mode_menu(chat_id)
    elif action in {"mode_all", "mode_orbs", "mode_orb_700", "mode_orb_200"}:
        mode_map = {
            "mode_all": "all",
            "mode_orbs": "orbs",
            "mode_orb_700": "orb_700",
            "mode_orb_200": "orb_200",
        }
        threading.Thread(
            target=change_mode_worker,
            args=(chat_id, mode_map[action]),
            daemon=True,
        ).start()
    elif action == "logs":
        send_message(chat_id, logs_text(), keyboard=True)
    elif action == "claim":
        send_message(chat_id, "💎 Đang kiểm tra các Quest Orb đã hoàn thành...", keyboard=False)
        threading.Thread(target=manual_claim_worker, args=(chat_id,), daemon=True).start()
    else:
        show_menu(
            chat_id,
            "Lệnh: /run /stop /status /quests /token /mode /orb700 /orb200 /orbs /all /claim /logs /id",
        )

    if callback_id:
        answer_callback(callback_id, "Đã xử lý")


COMMAND_ACTIONS = {
    "/start": "start",
    "/menu": "menu",
    "/run": "run",
    "/quest": "run",
    "/stop": "stop",
    "/status": "status",
    "/quests": "quests",
    "/progress": "quests",
    "/q": "quests",
    "/mode": "mode_menu",
    "/orb700": "mode_orb_700",
    "/orb200": "mode_orb_200",
    "/orbs": "mode_orbs",
    "/all": "mode_all",
    "/claim": "claim",
    "/orb": "claim",
    "/logs": "logs",
    "/log": "logs",
    "/id": "id",
    "/myid": "id",
}


def handle_text_message(message):
    chat_id = message.get("chat", {}).get("id")
    user_id = message.get("from", {}).get("id")
    message_id = message.get("message_id")
    text = (message.get("text") or "").strip()
    if not chat_id or not user_id:
        return

    first = text.split()[0].lower().split("@")[0] if text else ""

    # /token <token>
    if first == "/token":
        rest = text[len(text.split()[0]):].strip()
        force = False
        if rest.lower().startswith("force"):
            force = True
            rest = rest[5:].strip()
        token = extract_token(rest, from_command=True)
        if token:
            handle_token_message(chat_id, user_id, message_id, token, force=force)
        elif authorized(user_id):
            send_message(chat_id, TOKEN_HELP)
        else:
            send_message(chat_id, "⛔ Bạn không có quyền điều khiển bot này.")
        return

    # Dán thẳng token (không có lệnh)
    if not first.startswith("/"):
        token = extract_token(text)
        if token:
            handle_token_message(chat_id, user_id, message_id, token)
            return

    handle_action(chat_id, user_id, COMMAND_ACTIONS.get(first, "menu"))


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
                    handle_text_message(update["message"])
                elif "callback_query" in update:
                    cb = update["callback_query"]
                    callback_id = cb.get("id")
                    user_id = cb.get("from", {}).get("id")
                    message = cb.get("message", {})
                    chat_id = message.get("chat", {}).get("id")
                    message_id = message.get("message_id")
                    action = (cb.get("data") or "").strip().lower()
                    if chat_id and user_id:
                        handle_action(chat_id, user_id, action, callback_id, message_id)

        except requests.exceptions.ReadTimeout:
            continue
        except Exception as exc:
            add_log(f"Polling lỗi: {type(exc).__name__}: {exc}")
            time.sleep(5)


def auto_claim_worker():
    if not AUTO_CLAIM_ORBS:
        add_log("AUTO_CLAIM_ORBS đang tắt.")
        return

    add_log(f"Auto claim Orb đã bật; kiểm tra mỗi {CLAIM_CHECK_INTERVAL}s.")
    shutdown_event.wait(12)
    while not shutdown_event.is_set():
        try:
            if token_state == "ok":
                claim_orbs_once(notify_user=True)
        except Exception as exc:
            add_log(f"Auto claim worker lỗi: {type(exc).__name__}: {exc}")
        shutdown_event.wait(CLAIM_CHECK_INTERVAL)


# ---------------------------------------------------------------- Flask

@app.get("/")
def root():
    return "OK", 200


@app.get("/health")
def health():
    return jsonify({
        "ok": True,
        "service": "discord-quest-controller",
        "quest_running": process_running(),
        "token_state": token_state,
        "auto_claim_orbs": AUTO_CLAIM_ORBS,
        "quest_mode": quest_mode,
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
    threading.Thread(target=auto_claim_worker, daemon=True).start()
    threading.Thread(target=watcher_worker, daemon=True).start()

    def delayed_start():
        global last_account_id
        time.sleep(3)
        if not DISCORD_TOKEN:
            add_log("Chưa có DISCORD_TOKEN.")
            notify("⚠️ Bot đã khởi động nhưng chưa có Discord token. Gửi /token <token> để bắt đầu.", keyboard=False)
            return
        status, info = check_token(DISCORD_TOKEN)
        if status == "invalid":
            on_token_invalid("token trong Environment không hợp lệ")
            return
        if status == "valid":
            last_account_id = str(_g(info, "id", default="")) or None
        if AUTO_START:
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
        add_log("CẢNH BÁO: DISCORD_TOKEN chưa được cấu hình (có thể gửi qua Telegram bằng /token).")

    launch_background_threads()

    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
