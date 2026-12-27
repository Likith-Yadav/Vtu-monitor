#!/usr/bin/env python3
"""Monitor the complete VTU Internyet Free and Stipend feeds."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

load_dotenv()

BASE_URL = "https://vtu.internyet.in"
DEFAULT_LIST_URL = f"{BASE_URL}/internships"
API_URL = "https://vtuapi.internyet.in/api/v2/internships"

STATE_FILE = Path(os.getenv("STATE_FILE", "seen.json"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "").strip()
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
ALERT_EMAIL_TO = os.getenv("ALERT_EMAIL_TO", "").strip() or GMAIL_ADDRESS

CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "180"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "30"))
ALLOWED_TYPES = {x.strip().lower() for x in os.getenv("ALLOWED_TYPES", "free,stipend").split(",") if x.strip()}
DOMAIN_KEYWORDS = [x.strip().lower() for x in os.getenv("DOMAIN_KEYWORDS", "").split(",") if x.strip()]
CATCH_UP_DAYS = int(os.getenv("CATCH_UP_DAYS", "7"))
IST = ZoneInfo("Asia/Kolkata")
AI_PATTERN = re.compile(
    r"\b(?:ai|ml|aiml|gen[ -]?ai|ai[ -]?ml|generative ai|artificial intelligence|"
    r"machine learning|deep learning|computer vision|neural networks?|"
    r"natural language processing|nlp|llms?|large language models?|agentic ai|chatbots?)\b",
    re.I,
)
BLR_PATTERN = re.compile(r"\b(?:bengaluru|bangalore|bengalooru|bangaluru|blr)\b", re.I)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("internyet-watcher")


def strip_html(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    for a in soup.find_all("a", href=True):
        a.replace_with(f"{a.get_text(strip=True)}: {a['href']}")
    return soup.get_text("\n")


def send_telegram(message_html: str, reply_markup: Optional[dict] = None) -> bool:
    chats = set(re.split(r"[\s,]+", TELEGRAM_CHAT_ID)) - {""}
    if not TELEGRAM_BOT_TOKEN or not chats:
        log.error("Telegram credentials are incomplete.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    delivered = 0
    for chat in chats:
        payload = {"chat_id": chat, "text": message_html, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        for attempt in range(3):
            try:
                response = requests.post(url, json=payload, timeout=20)
                data = response.json()
                if response.ok and data.get("ok") is True:
                    delivered += 1
                    break
                code = data.get("error_code", response.status_code)
                log.error("Telegram rejected message (code %s)", code)
                if code != 429 and code < 500:
                    break
                delay = (data.get("parameters") or {}).get("retry_after", 2 ** attempt)
            except (requests.RequestException, ValueError) as exc:
                # A requests exception can contain the bot token in its URL.
                log.error("Telegram request failed (%s)", type(exc).__name__)
                delay = 2 ** attempt
            if attempt < 2:
                time.sleep(delay)
    log.info("Telegram accepted message for %d/%d chats", delivered, len(chats))
    return delivered == len(chats)


def send_gmail(subject: str, message_html: str) -> bool:
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD or not ALERT_EMAIL_TO:
        log.info("Gmail not configured; skipping email alert.")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = ALERT_EMAIL_TO

    plain_body = strip_html(message_html)
    html_body = (
        '<div style="font-family:Arial,sans-serif;line-height:1.5;color:#222;">'
        + message_html.replace("\n", "<br>")
        + "</div>"
    )
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    recipients = [addr.strip() for addr in ALERT_EMAIL_TO.split(",") if addr.strip()]
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
            server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            server.sendmail(GMAIL_ADDRESS, recipients, msg.as_string())
        log.info("Gmail alert sent.")
        return True
    except (smtplib.SMTPException, OSError) as exc:
        log.error("Gmail send failed: %s", exc)
        return False


def send_notifications(subject: str, message_html: str) -> bool:
    telegram = bool(TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID or os.getenv("REQUIRE_TELEGRAM") == "true")
    if telegram and not send_telegram(message_html):
        return False
    if GMAIL_ADDRESS and GMAIL_APP_PASSWORD:
        mail_ok = send_gmail(subject, message_html)
        return telegram or mail_ok
    return telegram


def load_state() -> Dict[str, dict]:
    if not STATE_FILE.exists():
        return {}
    # Never overwrite a damaged snapshot with a silent new baseline.
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not all(isinstance(v, dict) for v in state.values()):
        raise ValueError("Invalid watcher state")
    return state


def save_state(state: Dict[str, dict]) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def is_ai(item: dict) -> bool:
    text = " ".join(str(item.get(k) or "") for k in (
        "title", "category", "categories", "skills", "description", "raw_snippet"
    ))
    return bool(AI_PATTERN.search(text))


def is_bengaluru(item: dict) -> bool:
    return bool(BLR_PATTERN.search(item.get("location") or (item.get("city") or {}).get("name") or ""))


def priority(item: dict) -> int:
    return 2 * int(is_bengaluru(item)) + int(is_ai(item))


def matches_filters(item: dict) -> bool:
    kind = (item.get("type") or "").lower()
    if kind not in {"free", "stipend"} or (ALLOWED_TYPES and kind not in ALLOWED_TYPES):
        return False
    if not DOMAIN_KEYWORDS:
        return True
    text = " ".join(str(item.get(k) or "") for k in ("title", "company", "category", "raw_snippet")).lower()
    return any(is_ai(item) if kw == "ai" else kw in text for kw in DOMAIN_KEYWORDS)


def normalize(row: dict) -> dict:
    slug = row["slug"]
    company = row.get("company") or {}
    status = "scrutiny" if company.get("is_under_scrutiny") else "open"
    if company.get("is_application_enabled") is False:
        status = "closed"
    amount = row.get("stipend")
    if amount in (None, ""):
        amount = row.get("fee")
    return {
        "id": slug,
        "title": (row.get("title") or slug)[:140],
        "company": (company.get("name") or "")[:100],
        "type": row["type"],
        "status": status,
        "location": ((row.get("city") or {}).get("name") or "").strip(),
        "mode": row.get("work_mode") or "",
        "duration": str(row.get("duration") or ""),
        "stipend_or_fee": "" if amount in (None, "") else f"Rs {amount}",
        "deadline": row.get("deadline") or "",
        "total_positions": row.get("total_positions"),
        "url": f"{DEFAULT_LIST_URL}/{quote(slug, safe='+%')}",
        "raw_snippet": (row.get("description") or "")[:500],
        "listing_id": row["id"],
        **{key: row[key] for key in ("category", "categories", "skills") if row.get(key)},
    }


def fetch_all_listings(session: requests.Session) -> Dict[str, dict]:
    """Only a complete API snapshot can be compared to the previous scan."""
    items = {}
    for kind in ("Free", "Stipend"):
        page = 1
        total = None
        before = len(items)
        while True:
            response = session.get(
                API_URL, params={"internship_type": kind, "page": page},
                headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"},
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            data = response.json()
            meta = data["meta"]["pagination"]
            if total is None:
                total = meta["total"]
            if (data.get("success") is False or not data["data"] or meta["current_page"] != page
                    or meta["total"] != total or meta["has_more"] != (page < meta["last_page"])):
                raise ValueError(f"Incomplete or shifting {kind} feed on page {page}")
            for row in data["data"]:
                if row["type"] != kind or not row["slug"] or row["slug"] in items:
                    raise ValueError(f"Invalid or repeated listing on {kind} page {page}")
                items[row["slug"]] = normalize(row)
            if not meta["has_more"]:
                break
            page += 1
        if len(items) - before != total:
            raise ValueError(f"Incomplete {kind} feed, expected {total} listings")
        log.info("%s: %d listings on %d pages", kind, total, page)
    return items


def past_deadline(item: dict) -> bool:
    deadline = item.get("deadline", "")
    return bool(deadline and deadline[:10] < datetime.now(IST).date().isoformat())


def changed_fields(prev: dict, item: dict) -> List[str]:
    labels = {
        "title": "title", "company": "company", "location": "location", "mode": "mode",
        "duration": "duration", "deadline": "deadline", "stipend_or_fee": "stipend/fee",
        "type": "type", "total_positions": "vacancies", "raw_snippet": "description",
        "category": "category", "categories": "categories", "skills": "skills",
    }
    return [label for key, label in labels.items() if prev.get(key) != item.get(key)]


def alert_reason(prev: Optional[dict], item: dict, cutoff: str) -> str:
    if not matches_filters(item):
        return ""
    if prev is None or not matches_filters(prev):
        return "New"
    if "listing_id" in prev and prev["listing_id"] != item["listing_id"]:
        return "Reposted"
    changes = changed_fields(prev, item)
    if prev.get("status") != item["status"]:
        changes.insert(0, "status")
    if changes:
        return f"Updated ({', '.join(changes)})"
    # Only legacy records have no API id. Migrating after delivery prevents replay.
    if ("listing_id" not in prev and CATCH_UP_DAYS > 0 and (prev.get("retry_alert") or prev.get("first_seen", "") >= cutoff)
            and not prev.get("total_positions") and item["status"] != "closed" and not past_deadline(item)):
        return "Catch-up"
    return ""


def format_alert(item: dict, reason: str) -> str:
    labels = {3: "⭐ Bengaluru AI", 2: "Bengaluru", 1: "AI", 0: ""}
    status = {"scrutiny": "Under scrutiny", "closed": "Closed", "open": "Listed"}[item["status"]]
    if past_deadline(item):
        status += " · Deadline passed"
    heading = " · ".join(filter(None, [labels[priority(item)], reason, status]))
    details = [item["type"], item["stipend_or_fee"], item["location"], item["mode"]]
    if item["total_positions"] is not None:
        details.append(f'{item["total_positions"]} positions')
    if item["duration"]:
        details.append("Duration " + item["duration"])
    details.append("Due " + (item["deadline"] or "unspecified"))
    return (
        f'<b>{escape(heading)}</b>\n'
        f'<a href="{escape(item["url"])}">{escape(item["title"])}</a>'
        f' · {escape(item["company"])}\n'
        + escape(" · ".join(filter(None, details)))
    )


def batches(alerts):
    batch = []
    size = 0
    for item, reason in sorted(alerts, key=lambda pair: priority(pair[0]), reverse=True):
        body = format_alert(item, reason)
        units = len(body.encode("utf-16-le")) // 2 + 2
        if batch and size + units > 3900:
            yield batch
            batch, size = [], 0
        batch.append((item, body))
        size += units
    if batch:
        yield batch


def run_check(session: requests.Session, notify_initial: bool = False) -> bool:
    previous = load_state()
    state = previous.copy()
    current = fetch_all_listings(session)
    if not current:
        raise ValueError("Empty VTU snapshot")
    now = datetime.now(timezone.utc)
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    cutoff = (now - timedelta(days=CATCH_UP_DAYS)).strftime(stamp)
    first_run = not state
    alerts = []
    for key, item in current.items():
        prev = state.get(key)
        if prev is None:
            item["first_seen"] = now.strftime(stamp)
        elif prev.get("first_seen"):
            item["first_seen"] = prev["first_seen"]
        reason = "" if first_run else alert_reason(prev, item, cutoff)
        if reason:
            alerts.append((item, reason))
            if reason == "Catch-up":
                state[key] = dict(prev, retry_alert=True)
        else:
            state[key] = item

    for key, prev in list(state.items()):
        if key in current or prev.get("status") == "closed":
            continue
        # Old snapshots include stale entries that never passed the vacancy filter.
        if "listing_id" not in prev or not matches_filters(prev):
            state[key] = dict(prev, status="closed")
        elif prev.get("missing"):
            alerts.append((dict(prev, status="closed"), "Removed from feed"))
        else:
            state[key] = dict(prev, missing=True)

    log.info("Scan complete: %d listings, %d alerts, %d Bengaluru AI matches among alerts",
             len(current), len(alerts), sum(priority(item) == 3 for item, _ in alerts))
    if first_run and notify_initial:
        if not send_notifications("VTU watcher started", f"VTU watcher started · Tracking {len(current)} listings"):
            return False

    # Failed and unattempted batches keep their previous records for the next poll.
    for index, batch in enumerate(batches(alerts)):
        if index:
            time.sleep(1.2)
        message = "\n\n".join(body for _, body in batch)
        if not send_notifications(f"VTU internships · {len(batch)} alerts", message):
            log.error("Delivery failed. Remaining listings will be retried next scan.")
            save_state(state)
            return False
        for item, _ in batch:
            state[item["id"]] = item
        save_state(state)
    if not alerts and (first_run or state != previous):
        save_state(state)
    return True


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Monitor VTU Internyet for Free/Stipend openings.")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit.")
    parser.add_argument("--test-telegram", action="store_true", help="Send a test Telegram message.")
    parser.add_argument("--test-email", action="store_true", help="Send a test Gmail alert.")
    parser.add_argument("--test-all", action="store_true", help="Test all configured channels.")
    args = parser.parse_args(argv)

    if args.test_telegram:
        return 0 if send_telegram("<b>VTU Internyet Watcher</b> test alert is working!") else 1
    if args.test_email:
        return 0 if send_gmail("[VTU Internyet] Test Alert", "<b>VTU Internyet Watcher</b> Gmail alert is working!") else 1
    if args.test_all:
        tg_ok = send_telegram("<b>VTU Internyet Watcher</b> test alert is working!")
        em_ok = send_gmail("[VTU Internyet] Test Alert", "<b>VTU Internyet Watcher</b> Gmail alert is working!")
        return 0 if (tg_ok or em_ok) else 1

    session = requests.Session()
    session.mount(API_URL, HTTPAdapter(max_retries=Retry(
        total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
    )))
    while True:
        try:
            ok = run_check(session, notify_initial=True)
        except Exception:
            log.exception("Scan failed")
            ok = False
        if args.once:
            return 0 if ok else 1
        time.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
