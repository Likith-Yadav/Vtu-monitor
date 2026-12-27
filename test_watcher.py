import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bot
import watcher as w


def listing(n=1, **changes):
    row = dict(id=n, slug=f"5-role-{n}", title="AI & ML", type="Free",
               city={"name": "Bangalore Rural"}, company={"name": "R&D"},
               deadline="2099-12-31", work_mode="Hybrid", total_positions=None)
    return w.normalize(dict(row, **changes))


class WatcherTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.multiple(w, STATE_FILE=Path(folder.name) / "seen.json",
                                         DOMAIN_KEYWORDS=[], ALLOWED_TYPES={"free", "stipend"},
                                         CATCH_UP_DAYS=7))
        self.enterContext(patch("time.sleep"))
        self.send = self.enterContext(patch.object(w, "send_notifications", return_value=True))
        self.feed = self.enterContext(patch.object(w, "fetch_all_listings"))
        self.base = listing()
        self.scan(self.base)

    def scan(self, *rows):
        self.feed.return_value = {v["id"]: v.copy() for v in rows}
        return w.run_check(Mock())

    def test_all_types_and_priorities(self):
        self.assertTrue(w.matches_filters(self.base))
        self.assertTrue(w.matches_filters(listing(type="Stipend", city=None)))
        self.assertFalse(w.matches_filters(listing(type="Paid")))
        for place in ("Bengaluru Urban", "Bangalore Rural", "Bengaluru Rural", "Bangalore"):
            self.assertEqual(w.priority(listing(city={"name": place})), 3)
        self.assertFalse(w.is_ai(listing(title="HTML trainee")))
        self.assertTrue(w.is_ai(listing(title="Engineer", category={"name": "Artificial Intelligence"})))

    def test_new_and_updated_once(self):
        new = listing(2, type="Stipend", stipend=8000)
        self.scan(self.base, new)
        self.assertIn("AI &amp; ML", self.send.call_args.args[1])
        self.scan(self.base, new)
        self.send.assert_called_once()
        update = dict(new, status="scrutiny", total_positions=15, deadline="2099-10-30")
        self.scan(self.base, update)
        self.assertIn("Updated (status, deadline, vacancies)", self.send.call_args.args[1])
        self.assertIn("Under scrutiny", self.send.call_args.args[1])
        self.assertEqual(self.send.call_count, 2)
        self.scan(self.base, dict(new, listing_id=10))
        self.assertIn("Reposted", self.send.call_args.args[1])

    def test_failed_delivery_retries(self):
        new = listing(2)
        self.send.return_value = False
        self.assertFalse(self.scan(self.base, new))
        self.assertNotIn(new["id"], w.load_state())
        self.send.return_value = True
        self.assertTrue(self.scan(self.base, new))
        self.assertIn(new["id"], w.load_state())
        self.assertEqual(self.send.call_count, 2)

    def test_migration_and_batches(self):
        rows = [listing(n, title="A" * 120, city=None) for n in range(2, 43)] + [self.base]
        state = {}
        for item in rows:
            prev = dict(item, first_seen=w.datetime.now(w.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            del prev["listing_id"]
            state[item["id"]] = prev
        w.save_state(state)
        self.send.side_effect = [True, False]
        self.assertFalse(self.scan(*rows))
        self.send.side_effect = None
        self.scan(*rows)
        self.scan(*rows)
        messages = [c.args[1] for n, c in enumerate(self.send.call_args_list) if n != 1]
        self.assertTrue(messages[0].startswith("<b>⭐ Bengaluru AI"))
        self.assertTrue(all(len(m.encode("utf-16-le")) <= 7800 for m in messages))
        self.assertEqual(sum(m.count("Catch-up") for m in messages), len(rows))
        for item in rows:
            self.assertEqual("".join(messages).count(item["url"] + '"'), 1)

    def test_silent_removal_then_reopening(self):
        other = listing(2)
        self.scan(self.base, other)
        self.send.reset_mock()
        self.scan(other)
        self.send.assert_not_called()
        self.scan(other)
        self.send.assert_not_called()
        self.assertEqual(w.load_state()[self.base["id"]]["status"], "closed")
        self.scan(self.base, other)
        self.send.assert_called_once()
        self.assertIn("Updated (status)", self.send.call_args.args[1])

    def test_skip_closed_and_expired_even_in_mixed_batch(self):
        self.scan(listing(company={"is_application_enabled": False}),
                  listing(2, is_closed_or_removed=True),
                  listing(3, is_application_enabled=False),
                  listing(4, deadline="2000-04-30"),
                  listing(5, title="Trainee Engineer", type="Stipend"))
        self.send.assert_called_once()
        body = self.send.call_args.args[1]
        self.assertEqual(body.count("<a href="), 1)
        self.assertIn("Trainee Engineer", body)
        self.assertEqual(len(w.load_state()), 5)

    def test_expired_update_silent_until_deadline_extended(self):
        self.scan(listing(deadline="2000-06-30"))
        self.scan(listing(deadline="2000-06-30", stipend=5000))
        self.send.assert_not_called()
        today = w.datetime.now(w.IST).date().isoformat()
        self.scan(listing(deadline=today, stipend=5000))
        self.send.assert_called_once()
        self.assertIn("Updated (deadline)", self.send.call_args.args[1])

    def test_bot_combines_both_types(self):
        self.scan(self.base, listing(2, type="Stipend"), listing(3, title="HTML"))
        with patch.object(bot, "load_seen", side_effect=w.load_state):
            rows = bot.fetch_matches({"ai", "blr", "free", "stipend"}, 5)
            self.assertEqual([r["type"] for r in rows], ["Stipend", "Free"])
            self.assertIn("R&amp;D", bot.item_lines(rows)[0])


class TransportTests(unittest.TestCase):
    def test_incomplete_feed_rejected(self):
        session = Mock()
        session.get.return_value.json.return_value = {
            "data": [{"slug": "role", "id": 5, "type": "Free"}],
            "meta": {"pagination": {"has_more": False, "total": 2, "last_page": 1, "current_page": 1}},
        }
        with self.assertRaises(ValueError):
            w.fetch_all_listings(session)

    @patch("time.sleep")
    @patch("watcher.requests.post")
    @patch.multiple(w, TELEGRAM_BOT_TOKEN="test", TELEGRAM_CHAT_ID="test")
    def test_rate_limit_and_rejection(self, post, sleep):
        post.return_value.json.side_effect = [
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 3}},
            {"ok": True}, {"ok": False, "error_code": 403},
        ]
        self.assertTrue(w.send_telegram("Message"))
        sleep.assert_called_once_with(3)
        self.assertFalse(w.send_telegram("Message"))
