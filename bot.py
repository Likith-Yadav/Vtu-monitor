#!/usr/bin/env python3
"""VTU Internyet Telegram bot: latest Free/Stipend listings with filter buttons"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from html import escape
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote

import requests
from dotenv import load_dotenv

from watcher import is_ai, is_bengaluru, past_deadline

load_dotenv()

SITE_BASE = "https://vtu.internyet.in"
STATE_FILE = Path(os.getenv("STATE_FILE", "seen.json"))
OFFSET_FILE = Path(os.getenv("BOT_OFFSET_FILE", "bot_offset.json"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
PER_PAGE = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("internyet-bot")

KINDS = {"both": "Both", "free": "Free", "stipend": "Stipend"}


def allowed_chats() -> set:
    return {c.strip() for c in re.split(r"[\s,]+", TELEGRAM_CHAT_ID) if c.strip()}


def api_post(method: str, payload: dict, files=None) -> Optional[dict]:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        r = requests.post(url, json=payload, timeout=20)
        data = r.json()
        if not data.get("ok"):
            log.error("Telegram %s error: %s", method, data.get("error_code"))
            return None
        return data
    except Exception as exc:
        log.error("Telegram %s failed: %s", method, type(exc).__name__)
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


def fetch_matches(kind: str = "both", local: bool = True) -> List[dict]:
    """Browse the same complete, saved scan as the watcher."""
    matches = []
    for rec in load_seen().values():
        if ("listing_id" not in rec or rec.get("missing") or rec.get("status") != "open"
                or rec["type"] not in ("Free", "Stipend") or past_deadline(rec)):
            continue
        if kind != "both" and rec["type"].lower() != kind:
            continue
        if local and not is_bengaluru(rec):
            continue
        if is_ai(rec):
            matches.append(rec)
    # Direct title matches first, then roles mentioning AI only in other fields.
    matches.sort(key=lambda r: (is_ai({"title": r["title"]}), r.get("first_seen") or "",
                                r["listing_id"]), reverse=True)
    return matches


def item_lines(items: List[dict]) -> str:
    lines = []
    for row in items:
        slug = quote(row["id"], safe="+%")
        title = escape(row["title"])
        company = escape(row["company"] or "Company unspecified")
        pay = row["type"]
        if pay == "Stipend" and row["stipend_or_fee"]:
            pay += " " + row["stipend_or_fee"].replace("Rs ", "₹")
        details = [pay, row["location"], row["mode"]]
        if row["deadline"]:
            details.append("Due " + row["deadline"])
        lines.append(
            f'<a href="{SITE_BASE}/internships/{slug}"><b>{title}</b></a>\n'
            f'{company}\n{escape(" · ".join(filter(None, details)))}'
        )
    return "\n\n".join(lines) or "No matching listings right now."


def keyboard(kind: str, local: bool, page: int, pages: int) -> list:
    # Store the selection on each message so buttons survive runner restarts.
    def button(label, selection, target):
        return {"text": label, "callback_data": f"roles|{int(local)}|{selection}|{target}"}

    rows = [[button(("✓ " if kind == key else "") + label, key, 1)
             for key, label in KINDS.items()]]
    nav = []
    if page > 1:
        nav.append(button("‹ Previous", kind, page - 1))
    if page < pages:
        nav.append(button("Next ›", kind, page + 1))
    if nav:
        rows.append(nav)
    return rows


def render(chat_id: str, kind: str = "both", local: bool = True, page: int = 1,
           message_id: Optional[int] = None) -> None:
    items = fetch_matches(kind, local)
    pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)
    page = min(max(1, page), pages)
    area = "Bengaluru Urban &amp; Rural" if local else "All locations"
    header = f"<b>AI / ML internships</b> · {area}"
    if pages > 1:
        header += f"\nPage {page} of {pages}"
    body = item_lines(items[(page - 1) * PER_PAGE:page * PER_PAGE])
    text = header + "\n\n" + body
    if items:
        text += "\n\n<i>Tap a title to view it on VTU. Remaining spots are unverified.</i>"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True,
               "reply_markup": {"inline_keyboard": keyboard(kind, local, page, pages)}}
    if message_id is not None:
        api_post("editMessageText", dict(payload, message_id=message_id))
    else:
        api_post("sendMessage", payload)


def handle_update(upd: dict) -> None:
    cq = upd.get("callback_query")
    msg = (cq or upd).get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    if cq:
        api_post("answerCallbackQuery", {"callback_query_id": cq["id"]})
    if chat_id not in allowed_chats():
        return
    if cq:
        data = cq.get("data", "")
        match = re.fullmatch(r"roles\|([01])\|(both|free|stipend)\|(\d{1,6})", data)
        if match:
            local, kind, page = match.groups()
            render(chat_id, kind, local == "1", int(page), msg["message_id"])
        elif data.startswith(("t|", "p|", "n|")) or data == "noop":
            # Replace an older menu when one of its filters is tapped.
            render(chat_id, message_id=msg["message_id"])
        return

    command = (msg.get("text") or "").strip().lower().partition(" ")[0].partition("@")[0]
    if command in ("/start", "/priority", "/latest"):
        render(chat_id)
    elif command in ("/free", "/stipend"):
        render(chat_id, kind=command[1:])
    elif command == "/ai":
        render(chat_id, local=False)


def poll(once: bool = False) -> None:
    offset = load_offset()
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/deleteWebhook", timeout=15)
    except Exception as exc:
        log.warning("deleteWebhook failed: %s", type(exc).__name__)
    log.info("Bot polling started for %d chat(s)", len(allowed_chats()))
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
                        log.exception("Update handling failed: %s", type(exc).__name__)
        except Exception as exc:
            log.error("Poll error: %s", type(exc).__name__)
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
