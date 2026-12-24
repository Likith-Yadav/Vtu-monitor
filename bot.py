#!/usr/bin/env python3
"""VTU Internyet Telegram bot: shows the latest Free/Stipend listings with filter buttons."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote

import requests
from dotenv import load_dotenv

load_dotenv()

API_BASE = "https://vtuapi.internyet.in/api/v2/internships"
SITE_BASE = "https://vtu.internyet.in"
STATE_FILE = Path(os.getenv("STATE_FILE", "seen.json"))
OFFSET_FILE = Path(os.getenv("BOT_OFFSET_FILE", "bot_offset.json"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
PAGE_SIZE = 18
PER_PAGE = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("internyet-bot")

FILTERS = {
    "free": ("Free", {"internship_type": "Free"}),
    "stipend": ("Stipend", {"internship_type": "Stipend"}),
    "remote": ("Remote", {"internship_mode": "Remote"}),
    "blr": ("Bengaluru", {"city_id": 224}),
    "today": ("Today", {}),
}
DEFAULT_FILTER = "free"


def allowed_chats() -> set:
    return {c.strip() for c in re.split(r"[\s,]+", TELEGRAM_CHAT_ID) if c.strip()}


def api_post(method: str, payload: dict, files=None) -> Optional[dict]:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        r = requests.post(url, json=payload, timeout=20)
        data = r.json()
        if not data.get("ok"):
            log.error("Telegram %s error: %s", method, data)
            return None
        return data
    except Exception as exc:
        log.error("Telegram %s failed: %s", method, exc)
        return None


def load_offset() -> int:
    try:
        return int(json.loads(OFFSET_FILE.read_text())["offset"])
    except Exception:
        return 0


def save_offset(offset: int) -> None:
    OFFSET_FILE.write_text(json.dumps({"offset": offset}))


def load_seen() -> Dict[str, dict]:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def fetch_latest(filters: dict, page: int = 1) -> List[dict]:
    api_page = ((page - 1) * PER_PAGE) // PAGE_SIZE + 1
    offset_in_page = ((page - 1) * PER_PAGE) % PAGE_SIZE
    params = {"sort_by": "latest", "page": api_page}
    params.update(filters)
    try:
        r = requests.get(API_BASE, params=params, timeout=30,
                         headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        data = r.json().get("data", [])
        return data[offset_in_page:offset_in_page + PER_PAGE]
    except Exception as exc:
        log.error("API fetch failed: %s", exc)
        return []


def today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def item_lines(items: List[dict], seen: Dict[str, dict], only_today: bool) -> tuple[str, list]:
    lines = []
    buttons = []
    shown = 0
    for it in items:
        slug = it.get("slug", "")
        if only_today:
            rec = seen.get(slug) or {}
            if (rec.get("type") or "") not in ("Free", "Stipend"):
                continue
            if not (rec.get("first_seen") or "").startswith(today_utc()):
                continue
        title = it.get("title", "Untitled")
        comp = (it.get("company") or {}).get("name") or "Unknown"
        city = (it.get("city") or {}).get("name") or "Not specified"
        mode = it.get("work_mode") or "-"
        typ = it.get("type") or "-"
        pay = ""
        if it.get("stipend"):
            pay = f" | Stipend: Rs {it['stipend']}"
        elif it.get("fee"):
            pay = f" | Fee: Rs {it['fee']}"
        dl = it.get("deadline") or "-"
        lines.append(f"<b>{escape(title)}</b>\n{escape(comp)} | {escape(typ)} | {escape(city)} | {escape(mode)}{pay}\nDeadline: {dl}")
        buttons.append([{"text": f"Apply: {title[:40]}", "url": f"{SITE_BASE}/internships/{quote(slug)}"}])
        shown += 1
        if shown >= PER_PAGE:
            break
    return "\n\n".join(lines) if lines else "No listings found.", buttons


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def filter_keyboard(active: str, page: int) -> list:
    keys = list(FILTERS.keys())
    row1 = [{"text": ("[x] " if k == active else "") + FILTERS[k][0], "callback_data": f"f|{k}|{page}"} for k in keys[:3]]
    row2 = [{"text": ("[x] " if k == active else "") + FILTERS[k][0], "callback_data": f"f|{k}|{page}"} for k in keys[3:]]
    row3 = [{"text": "Prev", "callback_data": f"f|{active}|{max(1,page-1)}"},
            {"text": f"Page {page}", "callback_data": "noop"},
            {"text": "Next", "callback_data": f"f|{active}|{page+1}"}]
    return [row1, row2, row3]


def render(chat_id: str, active: str, page: int, message_id: Optional[int] = None) -> None:
    label, filters = FILTERS.get(active, FILTERS[DEFAULT_FILTER])
    seen = load_seen()
    items = fetch_latest(filters, page)
    only_today = active == "today"
    text, apply_btns = item_lines(items, seen, only_today)
    header = f"<b>Latest {label} internships</b> (page {page})\n\n"
    text = header + text
    if len(text) > 4000:
        text = text[:4000] + "..."
    kb = filter_keyboard(active, page) + apply_btns
    reply_markup = {"inline_keyboard": kb}
    if message_id:
        api_post("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML", "reply_markup": reply_markup})
    else:
        api_post("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "reply_markup": reply_markup})


def handle_update(upd: dict) -> None:
    if "callback_query" in upd:
        cq = upd["callback_query"]
        chat_id = str(cq["message"]["chat"]["id"])
        if chat_id not in allowed_chats():
            api_post("answerCallbackQuery", {"callback_query_id": cq["id"]})
            return
        data = cq.get("data", "")
        api_post("answerCallbackQuery", {"callback_query_id": cq["id"]})
        if data == "noop":
            return
        parts = data.split("|")
        if parts[0] == "f" and len(parts) >= 3:
            render(chat_id, parts[1], max(1, int(parts[2])), cq["message"]["message_id"])
        return

    msg = upd.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    if not chat_id or chat_id not in allowed_chats():
        return
    text = (msg.get("text") or "").strip().lower()
    if text.startswith("/start") or text.startswith("/latest"):
        render(chat_id, DEFAULT_FILTER, 1)
    elif text.startswith("/free"):
        render(chat_id, "free", 1)
    elif text.startswith("/stipend"):
        render(chat_id, "stipend", 1)


def poll(once: bool = False) -> None:
    offset = load_offset()
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/deleteWebhook", timeout=15)
    except Exception as exc:
        log.warning("deleteWebhook failed: %s", exc)
    log.info("Bot polling started (offset=%s). Allowed chats: %s", offset, allowed_chats())
    while True:
        try:
            r = requests.get(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                             params={"offset": offset, "timeout": 25}, timeout=35)
            data = r.json()
            if data.get("ok"):
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    save_offset(offset)
                    try:
                        handle_update(upd)
                    except Exception as exc:
                        log.exception("Update handling failed: %s", exc)
        except Exception as exc:
            log.error("Poll error: %s", exc)
            time.sleep(5)
        if once:
            return


def main() -> int:
    if not TELEGRAM_BOT_TOKEN:
        log.error("TELEGRAM_BOT_TOKEN not set")
        return 1
    if "--once" in sys.argv:
        poll(once=True)
        return 0
    poll(once=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
