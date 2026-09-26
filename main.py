#!/usr/bin/env python3
"""
Discord Quest Auto-Completer - Render-friendly variant.

Changes vs upstream behavior:
- 429 on enroll/progress is deferred instead of blocking the whole process with long sleep.
- Per-quest retry timestamps let other quests continue while one quest is cooling down.
- Quest IDs are only marked completed after the API reports completion.
- HTTP calls have timeouts.
- Token can be read from DISCORD_TOKEN environment variable (recommended on Render).
"""

import base64
import json
import os
import random
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from typing import Optional

import requests

# ── Config ─────────────────────────────────────────────────────────────────────
API_BASE = os.getenv("DISCORD_API_BASE", "https://discord.com/api/v9").rstrip("/")
POLL_INTERVAL = max(15, int(os.getenv("POLL_INTERVAL", "60")))
HEARTBEAT_INTERVAL = max(10, int(os.getenv("HEARTBEAT_INTERVAL", "20")))
HTTP_TIMEOUT = max(10, int(os.getenv("HTTP_TIMEOUT", "30")))
AUTO_ACCEPT = os.getenv("AUTO_ACCEPT", "true").strip().lower() in {"1", "true", "yes", "on"}
LOG_PROGRESS = os.getenv("LOG_PROGRESS", "true").strip().lower() in {"1", "true", "yes", "on"}
DEBUG = os.getenv("DEBUG", "true").strip().lower() in {"1", "true", "yes", "on"}

# Chế độ lọc Quest. bot.py truyền QUEST_MODE vào process này.
# all      = tất cả Quest hỗ trợ
# orbs     = tất cả Quest có thưởng Orb
# orb_700  = chỉ Quest có mốc thưởng 700 Orb
# orb_200  = chỉ Quest có mốc thưởng 200 Orb
VALID_QUEST_MODES = {"all", "orbs", "orb_700", "orb_200"}
QUEST_MODE = os.getenv("QUEST_MODE", "all").strip().lower()
if QUEST_MODE not in VALID_QUEST_MODES:
    QUEST_MODE = "all"

QUEST_MODE_LABELS = {
    "all": "TẤT CẢ NHIỆM VỤ",
    "orbs": "TẤT CẢ NHIỆM VỤ ORB",
    "orb_700": "CHỈ NHIỆM VỤ 700 ORB",
    "orb_200": "CHỈ NHIỆM VỤ 200 ORB",
}

# Giãn các lần enroll để giảm khả năng bị rate-limit.
ENROLL_DELAY_MIN = max(0.0, float(os.getenv("ENROLL_DELAY_MIN", "4")))
ENROLL_DELAY_MAX = max(ENROLL_DELAY_MIN, float(os.getenv("ENROLL_DELAY_MAX", "7")))

SUPPORTED_TASKS = [
    "WATCH_VIDEO",
    "PLAY_ON_DESKTOP",
    "STREAM_ON_DESKTOP",
    "PLAY_ACTIVITY",
    "WATCH_VIDEO_ON_MOBILE",
]


# ── Logging ────────────────────────────────────────────────────────────────────
class Colors:
    RESET = "\033[0m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    CYAN = "\033[96m"
    BOLD = "\033[1m"
    DIM = "\033[2m"


def log(msg: str, level: str = "info"):
    ts = datetime.now().strftime("%H:%M:%S")
    prefix = {
        "info": f"{Colors.CYAN}[INFO]{Colors.RESET}",
        "ok": f"{Colors.GREEN}[  OK]{Colors.RESET}",
        "warn": f"{Colors.YELLOW}[WARN]{Colors.RESET}",
        "error": f"{Colors.RED}[ ERR]{Colors.RESET}",
        "progress": f"{Colors.DIM}[PROG]{Colors.RESET}",
        "debug": f"{Colors.DIM}[DBG ]{Colors.RESET}",
    }.get(level, f"[{level.upper()}]")

    if level == "debug" and not DEBUG:
        return
    if LOG_PROGRESS or level != "progress":
        print(f"{Colors.DIM}{ts}{Colors.RESET} {prefix} {msg}", flush=True)


def format_wait(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {sec}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def parse_retry_after(response: requests.Response, default: float = 10.0) -> float:
    """Read Discord retry_after safely. Returns seconds."""
    value = None
    try:
        body = response.json()
        if isinstance(body, dict):
            value = body.get("retry_after")
    except Exception:
        pass

    if value is None:
        value = response.headers.get("Retry-After")

    try:
        wait = float(value)
    except Exception:
        wait = float(default)

    # Never hammer immediately after a 429.
    return max(1.0, wait)


# ── Build number fetcher ───────────────────────────────────────────────────────
def fetch_latest_build_number() -> int:
    """Scrape Discord web app to get the latest client_build_number."""
    fallback = 504649
    try:
        log("Đang lấy build number mới nhất từ Discord...", "info")
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        )
        r = requests.get("https://discord.com/app", headers={"User-Agent": ua}, timeout=15)
        if r.status_code != 200:
            log(f"Không lấy được trang Discord ({r.status_code}), dùng fallback", "warn")
            return fallback

        scripts = re.findall(r"/assets/([a-f0-9]+)\.js", r.text)
        if not scripts:
            scripts_alt = re.findall(r'src="(/assets/[^"]+\.js)"', r.text)
            scripts = [s.split("/")[-1].replace(".js", "") for s in scripts_alt]

        if not scripts:
            log("Không tìm thấy JS assets, dùng fallback", "warn")
            return fallback

        for asset_hash in scripts[-8:]:
            try:
                ar = requests.get(
                    f"https://discord.com/assets/{asset_hash}.js",
                    headers={"User-Agent": ua},
                    timeout=15,
                )
                m = re.search(r'buildNumber["\s:]+["\s]*(\d{5,7})', ar.text)
                if m:
                    bn = int(m.group(1))
                    log(f"Build number: {Colors.BOLD}{bn}{Colors.RESET}", "ok")
                    return bn
            except Exception:
                continue

        log(f"Không tìm thấy build number, dùng fallback {fallback}", "warn")
        return fallback
    except Exception as exc:
        log(f"Lỗi lấy build number: {exc}, dùng fallback {fallback}", "warn")
        return fallback


def make_super_properties(build_number: int) -> str:
    obj = {
        "os": "Windows",
        "browser": "Discord Client",
        "release_channel": "stable",
        "client_version": "1.0.9175",
        "os_version": "10.0.26100",
        "os_arch": "x64",
        "app_arch": "x64",
        "system_locale": "en-US",
        "browser_user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "discord/1.0.9175 Chrome/128.0.6613.186 "
            "Electron/32.2.7 Safari/537.36"
        ),
        "browser_version": "32.2.7",
        "client_build_number": build_number,
        "native_build_number": 59498,
        "client_event_source": None,
    }
    return base64.b64encode(json.dumps(obj).encode()).decode()


# ── HTTP helpers ───────────────────────────────────────────────────────────────
class DiscordAPI:
    def __init__(self, token: str, build_number: int):
        self.session = requests.Session()
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "discord/1.0.9175 Chrome/128.0.6613.186 "
            "Electron/32.2.7 Safari/537.36"
        )
        self.session.headers.update(
            {
                "Authorization": token,
                "Content-Type": "application/json",
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "User-Agent": ua,
                "X-Super-Properties": make_super_properties(build_number),
                "X-Discord-Locale": "en-US",
                "X-Discord-Timezone": "Asia/Ho_Chi_Minh",
                "Origin": "https://discord.com",
                "Referer": "https://discord.com/channels/@me",
            }
        )

    def get(self, path: str, **kwargs) -> requests.Response:
        url = f"{API_BASE}{path}"
        kwargs.setdefault("timeout", HTTP_TIMEOUT)
        log(f"GET {path}", "debug")
        r = self.session.get(url, **kwargs)
        log(f"  -> {r.status_code} ({len(r.content)} bytes)", "debug")
        return r

    def post(self, path: str, payload: Optional[dict] = None, **kwargs) -> requests.Response:
        url = f"{API_BASE}{path}"
        kwargs.setdefault("timeout", HTTP_TIMEOUT)
        log(f"POST {path}", "debug")
        r = self.session.post(url, json=payload, **kwargs)
        log(f"  -> {r.status_code} ({len(r.content)} bytes)", "debug")
        return r

    def validate_token(self) -> bool:
        try:
            r = self.get("/users/@me")
            if r.status_code == 200:
                user = r.json()
                name = user.get("username", "?")
                log(f"Đăng nhập: {Colors.BOLD}{name}{Colors.RESET} (ID: {user.get('id', '?')})", "ok")
                return True
            log(f"Token không hợp lệ (status {r.status_code})", "error")
            return False
        except Exception as exc:
            log(f"Không thể kết nối tới Discord: {exc}", "error")
            return False


# ── Quest helpers ──────────────────────────────────────────────────────────────
def _get(d: Optional[dict], *keys):
    if d is None:
        return None
    for key in keys:
        if key in d:
            return d[key]
    return None


def get_task_config(quest: dict) -> Optional[dict]:
    cfg = quest.get("config", {})
    return _get(cfg, "taskConfig", "task_config", "taskConfigV2", "task_config_v2")


def get_quest_name(quest: dict) -> str:
    cfg = quest.get("config", {})
    msgs = cfg.get("messages", {})
    name = _get(msgs, "questName", "quest_name")
    if name:
        return str(name).strip()
    game = _get(msgs, "gameTitle", "game_title")
    if game:
        return str(game).strip()
    app_name = cfg.get("application", {}).get("name")
    if app_name:
        return str(app_name)
    return f"Quest#{quest.get('id', '?')}"


def get_expires_at(quest: dict) -> Optional[str]:
    cfg = quest.get("config", {})
    return _get(cfg, "expiresAt", "expires_at")


def get_user_status(quest: dict) -> dict:
    us = _get(quest, "userStatus", "user_status")
    return us if isinstance(us, dict) else {}


def ensure_user_status(quest: dict) -> dict:
    us = get_user_status(quest)
    if us:
        return us
    # Keep the naming convention already used by the object if possible.
    key = "userStatus" if "userStatus" in quest else "user_status"
    quest[key] = {}
    return quest[key]


def is_completable(quest: dict) -> bool:
    expires = get_expires_at(quest)
    if expires:
        try:
            exp_dt = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            if exp_dt <= datetime.now(timezone.utc):
                return False
        except Exception:
            pass

    tc = get_task_config(quest)
    if not tc or "tasks" not in tc:
        return False
    tasks = tc["tasks"]
    return any(tasks.get(t) is not None for t in SUPPORTED_TASKS)


def is_enrolled(quest: dict) -> bool:
    return bool(_get(get_user_status(quest), "enrolledAt", "enrolled_at"))


def is_completed(quest: dict) -> bool:
    return bool(_get(get_user_status(quest), "completedAt", "completed_at"))


def get_task_type(quest: dict) -> Optional[str]:
    tc = get_task_config(quest)
    if not tc or "tasks" not in tc:
        return None
    for task in SUPPORTED_TASKS:
        if tc["tasks"].get(task) is not None:
            return task
    return None


def get_seconds_needed(quest: dict) -> int:
    tc = get_task_config(quest)
    task_type = get_task_type(quest)
    if not tc or not task_type:
        return 0
    try:
        return int(tc["tasks"][task_type].get("target", 0))
    except Exception:
        return 0


def get_seconds_done(quest: dict) -> float:
    task_type = get_task_type(quest)
    if not task_type:
        return 0.0
    progress = get_user_status(quest).get("progress", {}) or {}
    try:
        return float(progress.get(task_type, {}).get("value", 0) or 0)
    except Exception:
        return 0.0


def get_enrolled_at(quest: dict) -> Optional[str]:
    return _get(get_user_status(quest), "enrolledAt", "enrolled_at")


def get_orb_reward_amount(quest: dict):
    """Return (has_orb, base_orb, premium_orb) from Quest reward config."""
    cfg = quest.get("config", {}) or {}
    rewards_cfg = _get(cfg, "rewards_config", "rewardsConfig") or {}
    rewards = _get(rewards_cfg, "rewards") or []

    has_orb = False
    base = 0
    premium = 0
    for reward in rewards:
        if not isinstance(reward, dict):
            continue
        rtype = _get(reward, "type")
        orb = _get(reward, "orb_quantity", "orbQuantity") or 0
        premium_orb = _get(reward, "premium_orb_quantity", "premiumOrbQuantity") or 0
        try:
            orb = int(orb)
        except Exception:
            orb = 0
        try:
            premium_orb = int(premium_orb)
        except Exception:
            premium_orb = 0

        # Discord Quest Orb reward is commonly type 4. The quantity checks make
        # this tolerant if the schema/type changes but still exposes orb fields.
        if rtype == 4 or orb > 0 or premium_orb > 0:
            has_orb = True
            base += orb
            premium += premium_orb

    return has_orb, base, premium


def quest_matches_mode(quest: dict) -> bool:
    """Whether this Quest is allowed by the selected Telegram/Render mode."""
    if QUEST_MODE == "all":
        return True

    has_orb, base, premium = get_orb_reward_amount(quest)
    if not has_orb:
        return False
    if QUEST_MODE == "orbs":
        return True

    target = 700 if QUEST_MODE == "orb_700" else 200
    # Match either the normal or premium reward tier so the filter remains useful
    # for accounts where Discord exposes a different Orb tier.
    return base == target or premium == target


def orb_text(quest: dict) -> str:
    has_orb, base, premium = get_orb_reward_amount(quest)
    if not has_orb:
        return ""
    if base and premium and premium != base:
        return f" | Orb: {base} (premium {premium})"
    amount = base or premium
    return f" | Orb: {amount}" if amount else " | Orb"


# ── Core logic ─────────────────────────────────────────────────────────────────
class QuestAutocompleter:
    def __init__(self, api: DiscordAPI):
        self.api = api
        self.completed_ids = set()
        self.enroll_retry_at = {}  # qid -> unix timestamp
        self.quest_retry_at = {}   # qid -> unix timestamp (progress/heartbeat)
        self.fetch_retry_at = 0.0

    def _retry_due(self, table: dict, qid: str) -> bool:
        due = float(table.get(qid, 0) or 0)
        if due <= time.time():
            if qid in table:
                table.pop(qid, None)
            return True
        return False

    def _defer(self, table: dict, qid: str, wait: float):
        # Small jitter prevents all retries from landing on exactly the same second.
        table[qid] = time.time() + wait + random.uniform(0.5, 1.5)

    # ── Fetch quests ───────────────────────────────────────────────────────────
    def fetch_quests(self) -> list:
        if self.fetch_retry_at > time.time():
            remaining = self.fetch_retry_at - time.time()
            log(f"Fetch quest đang cooldown, còn {format_wait(remaining)}", "warn")
            return []

        try:
            r = self.api.get("/quests/@me")
            if r.status_code == 200:
                self.fetch_retry_at = 0.0
                data = r.json()
                if isinstance(data, dict):
                    quests = data.get("quests", [])
                    excluded = data.get("excluded_quests", [])
                    blocked = _get(data, "quest_enrollment_blocked_until")
                    if blocked:
                        log(f"Enrollment blocked until: {blocked}", "warn")
                    if excluded:
                        log(f"{len(excluded)} quest(s) excluded", "debug")
                    return quests
                if isinstance(data, list):
                    return data
                return []

            if r.status_code == 429:
                wait = parse_retry_after(r, 10)
                self.fetch_retry_at = time.time() + wait + 1
                log(
                    f"Rate limited khi quét Quest – không block process; thử lại sau {format_wait(wait + 1)}",
                    "warn",
                )
                return []

            log(f"Quest fetch lỗi ({r.status_code}): {r.text[:200]}", "warn")
            return []
        except Exception as exc:
            log(f"Error fetching quests: {exc}", "error")
            if DEBUG:
                traceback.print_exc()
            return []

    # ── Auto-accept ────────────────────────────────────────────────────────────
    def enroll_quest(self, quest: dict) -> bool:
        name = get_quest_name(quest)
        qid = str(quest.get("id", ""))
        if not qid:
            return False

        if not self._retry_due(self.enroll_retry_at, qid):
            return False

        try:
            r = self.api.post(
                f"/quests/{qid}/enroll",
                {
                    "location": 11,
                    "is_targeted": False,
                    "metadata_raw": None,
                    "metadata_sealed": None,
                    "traffic_metadata_raw": quest.get("traffic_metadata_raw"),
                    "traffic_metadata_sealed": quest.get("traffic_metadata_sealed"),
                },
            )

            if r.status_code == 429:
                wait = parse_retry_after(r, 10) + 1
                self._defer(self.enroll_retry_at, qid, wait)
                log(
                    f"Rate limited nhận \"{name}\" – bỏ qua tạm, tự thử lại sau {format_wait(wait)}",
                    "warn",
                )
                return False

            if r.status_code in (200, 201, 204):
                self.enroll_retry_at.pop(qid, None)
                # Mark locally so a temporary re-fetch failure does not lose the success.
                us = ensure_user_status(quest)
                if "enrolledAt" in us:
                    us["enrolledAt"] = datetime.now(timezone.utc).isoformat()
                else:
                    us["enrolled_at"] = datetime.now(timezone.utc).isoformat()
                log(f"Đã nhận: {Colors.BOLD}{name}{Colors.RESET}", "ok")
                return True

            log(f"Enroll \"{name}\" thất bại ({r.status_code}): {r.text[:200]}", "warn")
            return False
        except Exception as exc:
            log(f"Lỗi enroll \"{name}\": {exc}", "error")
            return False

    def auto_accept(self, quests: list) -> list:
        if not AUTO_ACCEPT:
            return quests

        unaccepted = [
            q
            for q in quests
            if (
                not is_enrolled(q)
                and not is_completed(q)
                and is_completable(q)
                and quest_matches_mode(q)
            )
        ]
        if not unaccepted:
            return quests

        due = []
        cooling = []
        now = time.time()
        for q in unaccepted:
            qid = str(q.get("id", ""))
            retry_at = float(self.enroll_retry_at.get(qid, 0) or 0)
            if retry_at > now:
                cooling.append((q, retry_at - now))
            else:
                due.append(q)

        if cooling:
            soonest = min(remain for _, remain in cooling)
            log(
                f"{len(cooling)} Quest đang cooldown enroll; gần nhất thử lại sau {format_wait(soonest)}",
                "info",
            )

        if not due:
            return quests

        log(f"Tìm thấy {len(due)} quest có thể auto-accept lúc này...", "info")
        accepted_any = False
        for index, quest in enumerate(due):
            accepted = self.enroll_quest(quest)
            accepted_any = accepted_any or accepted
            # Only space successful requests. A 429 is already deferred and should not stall others.
            if accepted and index < len(due) - 1:
                delay = random.uniform(ENROLL_DELAY_MIN, ENROLL_DELAY_MAX)
                log(f"Giãn {delay:.1f}s trước lần enroll tiếp theo", "debug")
                time.sleep(delay)

        if accepted_any:
            time.sleep(2)
            refreshed = self.fetch_quests()
            if refreshed:
                return refreshed
        return quests

    # ── Rate-limit handling for active quest progress ──────────────────────────
    def _defer_active_quest(self, qid: str, name: str, response: requests.Response, default: float = 10):
        wait = parse_retry_after(response, default) + 1
        self._defer(self.quest_retry_at, qid, wait)
        log(
            f"[{name}] bị rate limit – bỏ qua tạm để chạy Quest khác; tự thử lại sau {format_wait(wait)}",
            "warn",
        )

    # ── Complete: WATCH_VIDEO ──────────────────────────────────────────────────
    def complete_video(self, quest: dict) -> bool:
        name = get_quest_name(quest)
        qid = str(quest["id"])
        seconds_needed = get_seconds_needed(quest)
        seconds_done = get_seconds_done(quest)
        enrolled_at_str = get_enrolled_at(quest)

        try:
            enrolled_ts = (
                datetime.fromisoformat(enrolled_at_str.replace("Z", "+00:00")).timestamp()
                if enrolled_at_str
                else time.time()
            )
        except Exception:
            enrolled_ts = time.time()

        log(f"🎬 Video: {Colors.BOLD}{name}{Colors.RESET} ({seconds_done:.0f}/{seconds_needed}s)", "info")

        max_future = 10
        speed = 7
        interval = 1
        while seconds_done < seconds_needed:
            max_allowed = (time.time() - enrolled_ts) + max_future
            diff = max_allowed - seconds_done
            timestamp = min(seconds_needed, seconds_done + speed)

            if diff >= speed:
                try:
                    r = self.api.post(
                        f"/quests/{qid}/video-progress",
                        {"timestamp": min(seconds_needed, timestamp + random.random())},
                    )
                    if r.status_code == 200:
                        body = r.json()
                        if body.get("completed_at"):
                            log(f"✅ Hoàn thành: {Colors.BOLD}{name}{Colors.RESET}", "ok")
                            return True
                        seconds_done = timestamp
                        log(f"  [{name}] {seconds_done:.0f}/{seconds_needed}s", "progress")
                    elif r.status_code == 429:
                        self._defer_active_quest(qid, name, r, 5)
                        return False
                    else:
                        log(f"  Video progress lỗi ({r.status_code}): {r.text[:200]}", "warn")
                        if 400 <= r.status_code < 500:
                            return False
                except Exception as exc:
                    log(f"  Lỗi video progress: {exc}", "error")
                    return False

            if timestamp >= seconds_needed:
                break
            time.sleep(interval)

        try:
            r = self.api.post(f"/quests/{qid}/video-progress", {"timestamp": seconds_needed})
            if r.status_code == 429:
                self._defer_active_quest(qid, name, r, 5)
                return False
            if r.status_code == 200:
                body = r.json()
                if body.get("completed_at") or get_seconds_done(quest) >= seconds_needed:
                    log(f"✅ Hoàn thành: {Colors.BOLD}{name}{Colors.RESET}", "ok")
                    return True
        except Exception as exc:
            log(f"  Lỗi gửi progress cuối: {exc}", "error")

        # Do not falsely mark completed; next scan will verify server state.
        log(f"Chưa xác nhận được hoàn thành \"{name}\"; sẽ kiểm tra lại ở vòng sau", "warn")
        return False

    # ── Complete: PLAY_ON_DESKTOP / STREAM_ON_DESKTOP ──────────────────────────
    def complete_heartbeat(self, quest: dict) -> bool:
        name = get_quest_name(quest)
        qid = str(quest["id"])
        task_type = get_task_type(quest)
        seconds_needed = get_seconds_needed(quest)
        seconds_done = get_seconds_done(quest)
        remaining = max(0, seconds_needed - seconds_done)
        log(
            f"🎮 {task_type}: {Colors.BOLD}{name}{Colors.RESET} (~{int(remaining) // 60} phút còn lại)",
            "info",
        )

        pid = random.randint(1000, 30000)
        while seconds_done < seconds_needed:
            try:
                r = self.api.post(
                    f"/quests/{qid}/heartbeat",
                    {"stream_key": f"call:0:{pid}", "terminal": False},
                )
                if r.status_code == 200:
                    body = r.json()
                    progress_data = body.get("progress", {}) or {}
                    if task_type in progress_data:
                        seconds_done = float(progress_data[task_type].get("value", seconds_done) or seconds_done)
                    log(f"  [{name}] {seconds_done:.0f}/{seconds_needed}s", "progress")
                    if body.get("completed_at") or seconds_done >= seconds_needed:
                        log(f"✅ Hoàn thành: {Colors.BOLD}{name}{Colors.RESET}", "ok")
                        return True
                elif r.status_code == 429:
                    self._defer_active_quest(qid, name, r, 10)
                    return False
                else:
                    log(f"  Heartbeat lỗi ({r.status_code}): {r.text[:200]}", "warn")
                    if 400 <= r.status_code < 500:
                        return False
            except Exception as exc:
                log(f"  Lỗi heartbeat: {exc}", "error")
                return False

            time.sleep(HEARTBEAT_INTERVAL)

        try:
            self.api.post(
                f"/quests/{qid}/heartbeat",
                {"stream_key": f"call:0:{pid}", "terminal": True},
            )
        except Exception:
            pass

        log(f"✅ Hoàn thành: {Colors.BOLD}{name}{Colors.RESET}", "ok")
        return True

    # ── Complete: PLAY_ACTIVITY ────────────────────────────────────────────────
    def complete_activity(self, quest: dict) -> bool:
        name = get_quest_name(quest)
        qid = str(quest["id"])
        seconds_needed = get_seconds_needed(quest)
        seconds_done = get_seconds_done(quest)
        remaining = max(0, seconds_needed - seconds_done)
        log(
            f"🕹️ Activity: {Colors.BOLD}{name}{Colors.RESET} (~{int(remaining) // 60} phút còn lại)",
            "info",
        )
        stream_key = "call:0:1"

        while seconds_done < seconds_needed:
            try:
                r = self.api.post(
                    f"/quests/{qid}/heartbeat",
                    {"stream_key": stream_key, "terminal": False},
                )
                if r.status_code == 200:
                    body = r.json()
                    progress_data = body.get("progress", {}) or {}
                    if "PLAY_ACTIVITY" in progress_data:
                        seconds_done = float(
                            progress_data["PLAY_ACTIVITY"].get("value", seconds_done) or seconds_done
                        )
                    log(f"  [{name}] {seconds_done:.0f}/{seconds_needed}s", "progress")
                    if body.get("completed_at") or seconds_done >= seconds_needed:
                        break
                elif r.status_code == 429:
                    self._defer_active_quest(qid, name, r, 10)
                    return False
                else:
                    log(f"  Activity heartbeat lỗi ({r.status_code}): {r.text[:200]}", "warn")
                    if 400 <= r.status_code < 500:
                        return False
            except Exception as exc:
                log(f"  Lỗi activity: {exc}", "error")
                return False
            time.sleep(HEARTBEAT_INTERVAL)

        try:
            self.api.post(
                f"/quests/{qid}/heartbeat",
                {"stream_key": stream_key, "terminal": True},
            )
        except Exception:
            pass
        log(f"✅ Hoàn thành: {Colors.BOLD}{name}{Colors.RESET}", "ok")
        return True

    # ── Process a single quest ─────────────────────────────────────────────────
    def process_quest(self, quest: dict) -> bool:
        qid = str(quest.get("id", ""))
        name = get_quest_name(quest)
        task_type = get_task_type(quest)

        if not task_type:
            log(f"\"{name}\" – task không hỗ trợ, bỏ qua", "warn")
            return False
        if qid in self.completed_ids:
            return True
        if not self._retry_due(self.quest_retry_at, qid):
            remaining = self.quest_retry_at[qid] - time.time()
            log(f"\"{name}\" đang cooldown, còn {format_wait(remaining)}", "info")
            return False

        log(f"━━━ Bắt đầu: {Colors.BOLD}{name}{Colors.RESET} (task: {task_type}) ━━━", "info")
        success = False
        if task_type in ("WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE"):
            success = self.complete_video(quest)
        elif task_type in ("PLAY_ON_DESKTOP", "STREAM_ON_DESKTOP"):
            success = self.complete_heartbeat(quest)
        elif task_type == "PLAY_ACTIVITY":
            success = self.complete_activity(quest)

        # Critical fix: only remember as completed when completion really succeeded.
        if success:
            self.completed_ids.add(qid)
            self.quest_retry_at.pop(qid, None)
        return success

    # ── Main loop ──────────────────────────────────────────────────────────────
    def run(self):
        log("=" * 60, "info")
        log(f"{Colors.BOLD}Discord Quest Auto-Completer - Render Fix{Colors.RESET}", "info")
        log(
            f"Auto-accept: {'BẬT' if AUTO_ACCEPT else 'TẮT'} | Poll: {POLL_INTERVAL}s | "
            f"Enroll delay: {ENROLL_DELAY_MIN:.0f}-{ENROLL_DELAY_MAX:.0f}s",
            "info",
        )
        log(f"Chế độ Quest: {Colors.BOLD}{QUEST_MODE_LABELS[QUEST_MODE]}{Colors.RESET}", "ok")
        log("429 mode: DEFER/SKIP (không sleep dài làm kẹt cả process)", "ok")
        log("=" * 60, "info")

        cycle = 0
        while True:
            cycle += 1
            log(f"── Quét lần #{cycle} ──", "info")
            quests = self.fetch_quests()

            if not quests:
                if self.fetch_retry_at > time.time():
                    log(
                        f"Quét đang rate-limit; vòng sau sẽ kiểm tra lại (còn {format_wait(self.fetch_retry_at - time.time())})",
                        "info",
                    )
                else:
                    log("Không có quest nào hoặc chưa lấy được danh sách Quest", "info")
            else:
                total = len(quests)
                enrolled_count = sum(1 for q in quests if is_enrolled(q))
                completed_count = sum(1 for q in quests if is_completed(q))
                completable_count = sum(1 for q in quests if is_completable(q))
                selected_count = sum(1 for q in quests if is_completable(q) and quest_matches_mode(q))
                log(
                    f"Tổng: {total} quest | Enrolled: {enrolled_count} | "
                    f"Completed: {completed_count} | Completable: {completable_count} | "
                    f"Khớp chế độ: {selected_count}",
                    "info",
                )

                # Remove ids that the server confirms as completed.
                for q in quests:
                    if is_completed(q):
                        self.completed_ids.add(str(q.get("id", "")))

                for q in quests:
                    name = get_quest_name(q)
                    task = get_task_type(q) or "?"
                    if is_completed(q):
                        status = f"{Colors.GREEN}✓{Colors.RESET}"
                    elif is_enrolled(q):
                        status = f"{Colors.YELLOW}▶{Colors.RESET}"
                    else:
                        status = f"{Colors.DIM}○{Colors.RESET}"
                    chosen = "🎯" if quest_matches_mode(q) else "·"
                    log(f"  {chosen} {status} {name} [{task}]{orb_text(q)}", "info")

                quests = self.auto_accept(quests)

                now = time.time()
                actionable = []
                cooling = []
                for q in quests:
                    qid = str(q.get("id", ""))
                    if not (
                        is_enrolled(q)
                        and not is_completed(q)
                        and is_completable(q)
                        and quest_matches_mode(q)
                    ):
                        continue
                    if qid in self.completed_ids:
                        continue
                    retry_at = float(self.quest_retry_at.get(qid, 0) or 0)
                    if retry_at > now:
                        cooling.append((q, retry_at - now))
                    else:
                        actionable.append(q)

                if cooling:
                    log(f"{len(cooling)} quest đang cooldown do rate-limit; vẫn xử lý Quest khác", "info")

                if actionable:
                    log(f"\n{len(actionable)} quest(s) cần hoàn thành lúc này:", "info")
                    for q in actionable:
                        self.process_quest(q)
                else:
                    log("Không có quest nào cần hoàn thành ngay lúc này", "info")

            log(f"\nChờ {POLL_INTERVAL}s... (Ctrl+C để dừng)\n", "info")
            time.sleep(POLL_INTERVAL)


# ── Entry point ────────────────────────────────────────────────────────────────
def read_token() -> str:
    # Recommended on Render. This never prints the token.
    env_token = os.getenv("DISCORD_TOKEN", "").strip()
    if env_token:
        log("Đọc token từ biến môi trường DISCORD_TOKEN", "info")
        return env_token

    if len(sys.argv) > 1:
        return sys.argv[1].strip()

    if os.path.exists(".token"):
        with open(".token", "r", encoding="utf-8") as f:
            token = f.read().strip()
        log("Đọc token từ file .token", "info")
        return token

    # Local fallback only. On Render bot.py launches with stdin disabled.
    try:
        return input(f"{Colors.BOLD}Nhập Discord Token: {Colors.RESET}").strip()
    except EOFError:
        return ""


def main():
    print(
        f"""
{Colors.BOLD}{Colors.CYAN}╔══════════════════════════════════════════════╗
║     Discord Quest Auto-Completer             ║
║  Render fix · 429 defer · không block dài    ║
╚══════════════════════════════════════════════╝{Colors.RESET}
""",
        flush=True,
    )

    token = read_token()
    if not token:
        log("Token trống – thoát.", "error")
        sys.exit(1)

    build_number = fetch_latest_build_number()
    api = DiscordAPI(token, build_number)
    if not api.validate_token():
        sys.exit(1)

    completer = QuestAutocompleter(api)
    try:
        completer.run()
    except KeyboardInterrupt:
        print()
        log("Đã dừng.", "info")
        sys.exit(0)


if __name__ == "__main__":
    main()
