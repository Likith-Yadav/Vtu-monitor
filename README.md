# VTU Internyet Watcher

The watcher reads all pages of VTU's public Free and Stipend feeds. It excludes fee-based Paid programs. An unknown vacancy count is normal and does not block an alert.

Telegram gets new listings, reposts, reopenings and updates, including roles under scrutiny. The watcher silently records closures, removals and expired listings. A role due today remains eligible through the end of the day in India. Each listing links to VTU. A listed role may have eligibility restrictions. Check its page before applying.

**Bengaluru AI** results appear first, followed by other Bengaluru jobs, AI elsewhere and the remaining roles. This includes both Bangalore and Bengaluru, Urban and Rural, in any work mode. AI matching uses words in the title, description snippet and category or skill fields when supplied. VTU does not consistently provide category or full descriptions in its list API.

## Telegram commands

- `/start`, `/priority` and `/latest` show Free and Stipend AI/ML listings in Bengaluru Urban and Rural. Tap a title to open VTU.
- `/free` and `/stipend` narrow that view to one type. Choose **Both** to see both types again.
- `/ai` shows AI matches across all locations.

The menu reads the latest saved scan. It hides missing, closed, expired and under-scrutiny roles. Listings with AI keywords in the title appear first, ordered by when the watcher first saw them. VTU does not report remaining application slots. Menu choices do not change automatic alerts.

## GitHub Actions

1. Start a chat with your Telegram bot. Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in the repository's Actions secrets. Multiple chat IDs can be separated by commas or spaces. Never commit a token or chat ID.
2. Run **VTU Internyet Watcher** from Actions. Select **test_telegram** for a test only. Leave it unchecked to start monitoring. The workflow requires Telegram. Gmail is optional via `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` and optionally `ALERT_EMAIL_TO`.
3. On a fresh install the first scan records a baseline. When upgrading from the vacancy filter, the first successful scan also catches up listings first seen in the last seven days without vacancy counts, still listed and without a passed deadline. Records lacking a first-seen timestamp are not replayed.
4. Allow Actions to push `seen.json` to main. It contains public listing data and tracking metadata. Partial API scans fail without marking listings removed. Failed Telegram batches retain their previous records for retry. Delivery is at least once, so an interrupted push or partial multi-chat failure can cause a repeat.

Each job runs for about five hours and sleeps three minutes between scans. The half-hour schedule queues the next job without interrupting a running scan. GitHub scheduling can introduce gaps. A push to main restarts the watcher. Check the first scan step and the state commit to confirm the run.

## Local use

Use Python 3.12 with `pip install -r requirements.txt`. Copy `.env.example` to `.env` and set your own credentials. Run `python -m unittest -v test_watcher` offline, `python watcher.py --test-telegram` for delivery testing, and `python watcher.py` for continuous scans. Run `python bot.py` separately for commands, with only one polling bot per token. For Docker, use `docker compose up -d --build` for the watcher.

Leave `DOMAIN_KEYWORDS` empty to include all domains. Set it to `ai` for only AI matches. Set `CATCH_UP_DAYS=0` to skip the one-time catch-up.
