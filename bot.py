#!/usr/bin/env python3
"""VTU Internyet Telegram bot: latest Free/Stipend listings with filter buttons"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from watcher import IST, is_ai, is_bengaluru, past_deadline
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

# Toggle buttons. Each key maps to a label; active filters are combined (AND).
TOGGLES = {
    "free": "Free",
    "stipend": "Stipend",
    "blr": "Bengaluru",
    "remote": "Remote",
    "hybrid": "Hybrid",
    "onsite": "Onsite",
    "ai": "AI",
    "vac": "Vacancy",
    "today": "Today",
}
DEFAULT_TOGGLES = ("free", "stipend")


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


def today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def api_get(params: dict) -> dict:
    r = requests.get(API_BASE, params=params, timeout=30,
                     headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    return r.json()


def matches_local(item: dict, toggles: set, seen: Dict[str, dict]) -> bool:
    if "blr" in toggles and not is_bengaluru(item):
        return False
    if "ai" in toggles and not is_ai(item):
        return False
    if "vac" in toggles and not item.get("total_positions"):
        return False
    if "today" in toggles:
        rec = seen.get(item.get("slug") or "") or {}
        if not rec.get("first_seen") or datetime.fromisoformat(rec["first_seen"]).astimezone(IST).date().isoformat() != today_ist():
            return False
    return True


def fetch_matches(toggles: set, max_items: int) -> List[dict]:
    """Fetch latest Free/Stipend items from the API matching the toggles."""
    types = [t for t in ("Free", "Stipend") if t.lower() in toggles]
    if not types:
        types = ["Free", "Stipend"]
    modes = [m for m in ("Remote", "Hybrid", "Onsite") if m.lower() in toggles]
    city_ids = [224, 1] if "blr" in toggles else [None]

    seen = load_seen()
    # Use the complete snapshot so Free results never crowd out Stipend.
    if any("listing_id" in item for item in seen.values()):
        matches = []
        for rec in seen.values():
            if ("listing_id" not in rec or rec.get("missing") or rec["status"] == "closed"
                    or rec["type"] not in types or (modes and rec["mode"] not in modes)
                    or past_deadline(rec)):
                continue
            item = dict(rec, slug=rec["id"], city={"name": rec["location"]}, work_mode=rec["mode"],
                        company={"name": rec["company"], "is_under_scrutiny": rec["status"] == "scrutiny"})
            if matches_local(item, toggles, seen):
                matches.append(item)
        matches.sort(key=lambda row: row["listing_id"], reverse=True)
        return matches[:max_items]

    out: List[dict] = []
    for itype in types:
        for mode in (modes or [None]):
            for city_id in city_ids:
                page = 1
                while len(out) < max_items:
                    params = {"internship_type": itype, "sort_by": "latest", "page": page}
                    if mode:
                        params["internship_mode"] = mode
                    if city_id:
                        params["city_id"] = city_id
                    try:
                        data = api_get(params)
                    except Exception as exc:
                        log.error("API fetch failed: %s", type(exc).__name__)
                        return out
                    rows = data.get("data", [])
                    for it in rows:
                        if matches_local(it, toggles, seen):
                            out.append(it)
                            if len(out) >= max_items:
                                break
                    if len(out) >= max_items or not rows:
                        break
                    if not data.get("meta", {}).get("pagination", {}).get("has_more"):
                        break
                    page += 1
                if len(out) >= max_items:
                    break
            if len(out) >= max_items:
                break
        if len(out) >= max_items:
            break
    # dedupe keeping order
    uniq: Dict[str, dict] = {}
    for it in out:
        uniq.setdefault(it.get("slug") or str(it.get("id")), it)
    return list(uniq.values())


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def item_lines(items: List[dict]) -> tuple[str, list]:
    lines = []
    buttons = []
    for it in items:
        slug = it.get("slug", "")
        title = it.get("title", "Untitled")
        comp = (it.get("company") or {}).get("name") or "Unknown"
        city = (it.get("city") or {}).get("name") or "Not specified"
        mode = it.get("work_mode") or "-"
        typ = it.get("type") or "-"
        pay = ""
        if it.get("stipend_or_fee"):
            pay = " | " + escape(it["stipend_or_fee"])
        elif it.get("stipend"):
            pay = f" | Stipend: Rs {it['stipend']}"
        elif it.get("fee"):
            pay = f" | Fee: Rs {it['fee']}"
        vac = it.get("total_positions")
        vac_txt = f" | Vacancy: {vac} positions" if vac else ""
        dl = it.get("deadline") or "-"
        scrutinised = bool((it.get("company") or {}).get("is_under_scrutiny"))
        state = " <i>[Under Scrutiny]</i>" if scrutinised else ""
        lines.append(
            f"<b>{escape(title)}</b>{state}\n"
            f"{escape(comp)} | {escape(typ)} | {escape(city)} | {escape(mode)}{pay}{vac_txt}\n"
            f"Deadline: {escape(dl)}"
        )
        buttons.append([{"text": f"Apply: {title[:40]}", "url": f"{SITE_BASE}/internships/{quote(slug, safe='+%')}"}])
    return ("\n\n".join(lines) if lines else "No listings found for this filter."), buttons


def keyboard(toggles: set, page: int, apply_btns: list) -> list:
    def tb(k: str) -> dict:
        label = TOGGLES[k]
        return {"text": ("[x] " if k in toggles else "") + label, "callback_data": f"t|{k}|{page}"}

    rows = [
        [tb("free"), tb("stipend"), tb("blr"), tb("remote")],
        [tb("hybrid"), tb("onsite"), tb("ai"), tb("vac")],
        [tb("today")],
        [
            {"text": "Prev", "callback_data": f"p|{page}"},
            {"text": f"Page {page}", "callback_data": "noop"},
            {"text": "Next", "callback_data": f"n|{page}"},
        ],
    ]
    return rows + apply_btns


# In-memory per-chat toggle state (survives in the long-running loop process).
CHAT_TOGGLES: Dict[str, set] = {}


def get_toggles(chat_id: str) -> set:
    return CHAT_TOGGLES.setdefault(chat_id, set(DEFAULT_TOGGLES))


def toggle(chat_id: str, key: str) -> set:
    toggles = get_toggles(chat_id)
    if key in toggles:
        toggles.discard(key)
    else:
        if key == "free" and "stipend" in toggles:
            toggles.discard("stipend")
        if key == "stipend" and "free" in toggles:
            toggles.discard("free")
        toggles.add(key)
    return toggles


def render(chat_id: str, page: int = 1, message_id: Optional[int] = None) -> None:
    toggles = get_toggles(chat_id)
    max_items = page * PER_PAGE
    items = fetch_matches(toggles, max_items)
    page_items = items[(page - 1) * PER_PAGE: page * PER_PAGE]
    labels = ", ".join(TOGGLES[k] for k in TOGGLES if k in toggles) or "All"
    text, apply_btns = item_lines(page_items)
    header = f"<b>Latest internships</b> - {escape(labels)} (page {page})\n\n"
    text = header + text
    if len(text) > 4000:
        text = text[:4000] + "..."
    reply_markup = {"inline_keyboard": keyboard(toggles, page, apply_btns)}
    if message_id:
        api_post("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text,
                                    "parse_mode": "HTML", "reply_markup": reply_markup})
    else:
        api_post("sendMessage", {"chat_id": chat_id, "text": text,
                                "parse_mode": "HTML", "reply_markup": reply_markup})


def handle_update(upd: dict) -> None:
    if "callback_query" in upd:
        cq = upd["callback_query"]
        chat_id = str(cq["message"]["chat"]["id"])
        api_post("answerCallbackQuery", {"callback_query_id": cq["id"]})
        if chat_id not in allowed_chats():
            return
        data = cq.get("data", "")
        mid = cq["message"]["message_id"]
        if data == "noop":
            return
        parts = data.split("|")
        if parts[0] == "t" and len(parts) >= 2:
            toggle(chat_id, parts[1])
            render(chat_id, 1, mid)
        elif parts[0] in ("p", "n") and len(parts) >= 2:
            page = max(1, int(parts[1]) + (1 if parts[0] == "n" else -1))
            render(chat_id, page, mid)
        return

    msg = upd.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    if not chat_id or chat_id not in allowed_chats():
        return
    text = (msg.get("text") or "").strip().lower()
    if text.startswith("/start") or text.startswith("/latest"):
        render(chat_id, 1)
    elif text.startswith("/priority"):
        CHAT_TOGGLES[chat_id] = {"free", "stipend", "ai", "blr"}
        render(chat_id, 1)
    elif text.startswith("/ai"):
        CHAT_TOGGLES[str(chat_id)] = {"free", "stipend", "ai"}
        render(chat_id, 1)
    elif text.startswith("/free"):
        CHAT_TOGGLES[chat_id] = {"free"}
        render(chat_id, 1)
    elif text.startswith("/stipend"):
        CHAT_TOGGLES[chat_id] = {"stipend"}
        render(chat_id, 1)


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
