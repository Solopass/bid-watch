"""Offline checks for the broken-source alert. No network."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from scraper.health_alert import (
    ISSUE_LABEL,
    ISSUE_TITLE,
    GitHubClient,
    GitHubError,
    apply_decision,
    clean_error,
    collect_sources,
    days_broken,
    decide_alert,
    failure_start,
    is_long_broken,
    render_body,
    run,
    update_health_state,
)

EASTERN = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=EASTERN)


def _status(**overrides):
    doc = {
        "updated": NOW.isoformat(timespec="seconds"),
        "commbuys": {
            "status": "ok",
            "last_success": NOW.isoformat(timespec="seconds"),
            "last_error": None,
            "message": "ok",
        },
        "central_register": {
            "status": "skipped",
            "last_success": None,
            "last_error": None,
            "message": "Skipped: robots",
        },
        "feeds": {
            "msba": {
                "status": "ok",
                "label": "MSBA",
                "last_success": NOW.isoformat(timespec="seconds"),
                "last_error": None,
                "message": "ok",
            },
            "sam_gov": {
                "status": "skipped",
                "label": "SAM.gov",
                "last_success": None,
                "last_error": None,
                "message": "Skipped: SAM_GOV_API_KEY is not set.",
            },
        },
        "towns": {
            "Cambridge": {
                "status": "skipped",
                "last_success": None,
                "last_error": None,
                "message": "Skipped: human check",
                "sources": [
                    {
                        "type": "skipped",
                        "url": "https://www.cambridgema.gov/bids",
                        "status": "skipped",
                        "message": "Skipped: human check",
                    }
                ],
            },
            "Ashland": {
                "status": "ok",
                "last_success": NOW.isoformat(timespec="seconds"),
                "last_error": None,
                "message": None,
                "sources": [
                    {
                        "type": "civicplus",
                        "url": "https://www.ashlandmass.com/bids.aspx",
                        "status": "ok",
                        "message": None,
                    }
                ],
            },
        },
    }
    doc.update(overrides)
    return doc


class FakeGitHub:
    def __init__(self, open_issue=None, fail=False):
        self.open_issue = open_issue
        self.fail = fail
        self.created = []
        self.updated = []
        self.comments = []
        self.closed = []
        self.labels_ensured = 0

    def _maybe_fail(self):
        if self.fail:
            raise GitHubError("HTTP 500 for POST /issues: boom")

    def ensure_label(self):
        self._maybe_fail()
        self.labels_ensured += 1

    def find_open_alert_issue(self):
        self._maybe_fail()
        return self.open_issue

    def create_issue(self, title, body):
        self._maybe_fail()
        issue = {"number": 101, "title": title, "body": body, "labels": [ISSUE_LABEL]}
        self.created.append(issue)
        self.open_issue = issue
        return issue

    def update_issue(self, number, body):
        self._maybe_fail()
        self.updated.append({"number": number, "body": body})
        if self.open_issue:
            self.open_issue["body"] = body
        return self.open_issue

    def comment(self, number, body):
        self._maybe_fail()
        self.comments.append({"number": number, "body": body})
        return {"id": 1}

    def close_issue(self, number):
        self._maybe_fail()
        self.closed.append(number)
        self.open_issue = None
        return {"number": number, "state": "closed"}


class BrokenDayTests(unittest.TestCase):
    def test_days_broken_counts_whole_elapsed_days(self):
        start = datetime(2026, 12, 26, 12, 0, tzinfo=EASTERN)
        self.assertEqual(days_broken(start, NOW), 3)
        self.assertEqual(days_broken(NOW - timedelta(hours=47), NOW), 1)
        self.assertEqual(days_broken(NOW, NOW), 0)

    def test_three_day_threshold(self):
        just_under = NOW - timedelta(days=3) + timedelta(seconds=1)
        exactly = NOW - timedelta(days=3)
        self.assertFalse(is_long_broken(just_under, NOW))
        self.assertTrue(is_long_broken(exactly, NOW))
        self.assertTrue(is_long_broken(datetime(2026, 10, 28, 16, 8, tzinfo=EASTERN), NOW))

    def test_last_success_three_days_ago_is_enough(self):
        check = collect_sources(
            _status(
                feeds={
                    "msba": {
                        "status": "error",
                        "label": "MSBA",
                        "last_success": "2026-10-28T16:08:16-04:00",
                        "last_error": "2026-12-29T12:00:00-05:00",
                        "message": "MSBA capital planning page had no estimated bid schedule",
                    }
                }
            )
        )
        msba = next(item for item in check if item.source_id == "feed:msba")
        start = failure_start(msba, None, NOW)
        self.assertEqual(start, datetime(2026, 10, 28, 16, 8, 16, tzinfo=EASTERN))
        self.assertTrue(is_long_broken(start, NOW))
        self.assertGreaterEqual(days_broken(start, NOW), 3)

    def test_no_last_success_uses_stored_first_failure(self):
        checks = collect_sources(
            _status(
                feeds={
                    "massdevelopment": {
                        "status": "error",
                        "label": "MassDevelopment",
                        "last_success": None,
                        "last_error": "2026-12-29T12:00:00-05:00",
                        "message": "no posting headings",
                    }
                }
            )
        )
        feed = next(item for item in checks if item.source_id == "feed:massdevelopment")
        start = failure_start(
            feed,
            {"first_failed_at": "2026-12-07T19:05:53-05:00"},
            NOW,
        )
        self.assertEqual(start, datetime(2026, 12, 7, 19, 5, 53, tzinfo=EASTERN))
        self.assertTrue(is_long_broken(start, NOW))


class StatusWalkTests(unittest.TestCase):
    def test_skipped_is_not_broken(self):
        checks = collect_sources(_status())
        _, broken = update_health_state(checks, {"sources": {}}, NOW)
        self.assertEqual(broken, [])
        statuses = {item.source_id: item.status for item in checks}
        self.assertEqual(statuses["central_register"], "skipped")
        self.assertEqual(statuses["feed:sam_gov"], "skipped")
        self.assertEqual(statuses["town:Cambridge"], "skipped")

    def test_error_is_broken_ok_is_not(self):
        status = _status()
        status["commbuys"]["status"] = "error"
        status["commbuys"]["last_success"] = "2026-12-20T12:00:00-05:00"
        status["commbuys"]["last_error"] = NOW.isoformat(timespec="seconds")
        status["commbuys"]["message"] = "CSV export failed"
        checks = collect_sources(status)
        _, broken = update_health_state(checks, {"sources": {}}, NOW)
        ids = {item.source_id for item in broken}
        self.assertIn("commbuys", ids)
        self.assertNotIn("feed:msba", ids)
        self.assertNotIn("central_register", ids)

    def test_town_and_source_level_entries_are_both_checked(self):
        status = _status()
        status["towns"]["Ashland"] = {
            "status": "error",
            "last_success": "2026-11-30T18:46:27-05:00",
            "last_error": NOW.isoformat(timespec="seconds"),
            "message": "notices: HTTP 403",
            "sources": [
                {
                    "type": "civicplus",
                    "url": "https://www.ashlandmass.com/bids.aspx",
                    "status": "ok",
                    "message": None,
                },
                {
                    "type": "notices",
                    "url": "https://www.ashland.k12.ma.us/bid-notices",
                    "status": "error",
                    "message": "HTTP 403 for notices",
                },
            ],
        }
        checks = collect_sources(status)
        ids = [item.source_id for item in checks]
        self.assertIn("town:Ashland", ids)
        self.assertIn(
            "town:Ashland|notices|https://www.ashland.k12.ma.us/bid-notices",
            ids,
        )
        self.assertIn(
            "town:Ashland|civicplus|https://www.ashlandmass.com/bids.aspx",
            ids,
        )
        _, broken = update_health_state(checks, {"sources": {}}, NOW)
        broken_ids = {item.source_id for item in broken}
        self.assertIn("town:Ashland", broken_ids)
        self.assertIn(
            "town:Ashland|notices|https://www.ashland.k12.ma.us/bid-notices",
            broken_ids,
        )
        self.assertNotIn(
            "town:Ashland|civicplus|https://www.ashlandmass.com/bids.aspx",
            broken_ids,
        )
        notices = next(
            item
            for item in broken
            if item.source_id.endswith("https://www.ashland.k12.ma.us/bid-notices")
        )
        self.assertEqual(
            notices.broken_since,
            datetime(2026, 11, 30, 18, 46, 27, tzinfo=EASTERN),
        )
        self.assertTrue(notices.long_broken)

    def test_state_clears_when_source_recovers(self):
        status = _status()
        status["feeds"]["msba"] = {
            "status": "error",
            "label": "MSBA",
            "last_success": "2026-10-28T16:08:16-04:00",
            "last_error": NOW.isoformat(timespec="seconds"),
            "message": "missing schedule",
        }
        checks = collect_sources(status)
        state, broken = update_health_state(checks, {"sources": {}}, NOW)
        self.assertIn("feed:msba", state["sources"])
        self.assertTrue(broken)
        status["feeds"]["msba"]["status"] = "ok"
        status["feeds"]["msba"]["last_success"] = NOW.isoformat(timespec="seconds")
        status["feeds"]["msba"]["last_error"] = None
        recovered, broken = update_health_state(collect_sources(status), state, NOW)
        self.assertNotIn("feed:msba", recovered["sources"])
        self.assertEqual(broken, [])


class BodyAndDecisionTests(unittest.TestCase):
    def test_clean_error_strips_html_and_truncates(self):
        raw = (
            "HTTP 403 for https://example.test "
            "<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
            "<body>" + ("cloudflare " * 40) + "</body></html>"
        )
        cleaned = clean_error(raw)
        self.assertNotIn("<", cleaned)
        self.assertNotIn("DOCTYPE", cleaned)
        self.assertLessEqual(len(cleaned), 200)
        self.assertTrue(cleaned.startswith("HTTP 403"))
        truncated = (
            "HTTP 403 for https://www.ashland.k12.ma.us/bid-notices "
            '<!DOCTYPE html><html lang="en-US"><head><title>Just a moment...</title>'
            '<meta http-equiv="Content-Type" content="text/html; charset=UTF-8">'
            '<meta http-equiv="X-UA-Compatible" content'
        )
        cleaned_cut = clean_error(truncated)
        self.assertNotIn("<", cleaned_cut)
        self.assertNotIn("meta", cleaned_cut)
        self.assertIn("Just a moment", cleaned_cut)

    def test_issue_body_table_uses_eastern_times(self):
        status = _status()
        status["feeds"]["msba"] = {
            "status": "error",
            "label": "MSBA",
            "last_success": "2026-10-28T16:08:16-04:00",
            "last_error": NOW.isoformat(timespec="seconds"),
            "message": "MSBA capital planning page had no estimated bid schedule",
        }
        _, broken = update_health_state(collect_sources(status), {"sources": {}}, NOW)
        body = render_body(
            broken,
            NOW,
            "https://github.com/Solopass/bid-watch/actions/runs/99",
        )
        self.assertIn("| Source | Broken since (ET) | Days broken | Last error |", body)
        self.assertIn("MSBA", body)
        self.assertIn("ET", body)
        self.assertIn("Updated: Dec 29, 2026 12:00 PM ET", body)
        self.assertIn("https://github.com/Solopass/bid-watch/actions/runs/99", body)
        self.assertIn("Oct 28, 2026", body)

    def test_open_when_broken_three_days_and_no_issue(self):
        status = _status()
        status["feeds"]["msba"]["status"] = "error"
        status["feeds"]["msba"]["last_success"] = "2026-10-28T16:08:16-04:00"
        status["feeds"]["msba"]["last_error"] = NOW.isoformat(timespec="seconds")
        _, broken = update_health_state(collect_sources(status), {"sources": {}}, NOW)
        decision = decide_alert(broken, issue_open=False)
        self.assertEqual(decision.action, "open")

    def test_short_error_does_not_open_issue(self):
        status = _status()
        status["feeds"]["msba"]["status"] = "error"
        status["feeds"]["msba"]["last_success"] = (NOW - timedelta(days=1)).isoformat(
            timespec="seconds"
        )
        status["feeds"]["msba"]["last_error"] = NOW.isoformat(timespec="seconds")
        _, broken = update_health_state(collect_sources(status), {"sources": {}}, NOW)
        self.assertTrue(broken)
        self.assertFalse(broken[0].long_broken)
        decision = decide_alert(broken, issue_open=False)
        self.assertEqual(decision.action, "noop")

    def test_open_issue_stays_open_while_any_source_is_error(self):
        status = _status()
        status["feeds"]["msba"]["status"] = "error"
        status["feeds"]["msba"]["last_success"] = (NOW - timedelta(days=1)).isoformat(
            timespec="seconds"
        )
        status["feeds"]["msba"]["last_error"] = NOW.isoformat(timespec="seconds")
        _, broken = update_health_state(collect_sources(status), {"sources": {}}, NOW)
        decision = decide_alert(broken, issue_open=True)
        self.assertEqual(decision.action, "update")
        self.assertEqual(len(decision.sources), 1)

    def test_close_when_nothing_is_error(self):
        decision = decide_alert([], issue_open=True)
        self.assertEqual(decision.action, "close")
        self.assertIn("ok again", decision.comment)
        self.assertEqual(decide_alert([], issue_open=False).action, "noop")

    def test_apply_open_update_and_close_with_mock_api(self):
        client = FakeGitHub()
        status = _status()
        status["feeds"]["msba"]["status"] = "error"
        status["feeds"]["msba"]["last_success"] = "2026-10-28T16:08:16-04:00"
        status["feeds"]["msba"]["last_error"] = NOW.isoformat(timespec="seconds")
        status["feeds"]["msba"]["message"] = "missing schedule"
        _, broken = update_health_state(collect_sources(status), {"sources": {}}, NOW)
        body = render_body(broken, NOW, None)
        apply_decision(client, decide_alert(broken, False), body, [])
        self.assertEqual(len(client.created), 1)
        self.assertEqual(client.created[0]["title"], ISSUE_TITLE)
        self.assertEqual(client.labels_ensured, 1)

        apply_decision(client, decide_alert(broken, True), body + "\n", ["feed:msba"])
        self.assertEqual(len(client.updated), 1)
        self.assertEqual(client.comments, [])

        status["commbuys"]["status"] = "error"
        status["commbuys"]["last_success"] = "2026-12-01T12:00:00-05:00"
        status["commbuys"]["last_error"] = NOW.isoformat(timespec="seconds")
        _, broken_changed = update_health_state(
            collect_sources(status), {"sources": {}}, NOW
        )
        apply_decision(
            client,
            decide_alert(broken_changed, True),
            render_body(broken_changed, NOW, None),
            ["feed:msba"],
        )
        self.assertEqual(len(client.comments), 1)

        apply_decision(client, decide_alert([], True), "", ["feed:msba"])
        self.assertEqual(client.closed, [101])
        self.assertIn("ok again", client.comments[-1]["body"])

    def test_run_opens_issue_and_writes_state(self):
        status = _status()
        status["feeds"]["massdevelopment"] = {
            "status": "error",
            "label": "MassDevelopment",
            "last_success": "2026-12-07T19:05:53-05:00",
            "last_error": NOW.isoformat(timespec="seconds"),
            "message": "MassDevelopment RFP page had no posting headings",
        }
        client = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            status_path = Path(tmp) / "status.json"
            state_path = Path(tmp) / "health_state.json"
            status_path.write_text(json.dumps(status), encoding="utf-8")
            code = run(
                status_path=status_path,
                state_path=state_path,
                now=NOW,
                client=client,
                env={"GITHUB_REPOSITORY": "Solopass/bid-watch", "GITHUB_RUN_ID": "7"},
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(client.created), 1)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("feed:massdevelopment", saved["sources"])
            self.assertIn("feed:massdevelopment", saved["alerted_source_ids"])

    def test_api_failure_does_not_raise(self):
        status = _status()
        status["feeds"]["msba"]["status"] = "error"
        status["feeds"]["msba"]["last_success"] = "2026-10-28T16:08:16-04:00"
        status["feeds"]["msba"]["last_error"] = NOW.isoformat(timespec="seconds")
        client = FakeGitHub(fail=True)
        with tempfile.TemporaryDirectory() as tmp:
            status_path = Path(tmp) / "status.json"
            state_path = Path(tmp) / "health_state.json"
            status_path.write_text(json.dumps(status), encoding="utf-8")
            code = run(
                status_path=status_path,
                state_path=state_path,
                now=NOW,
                client=client,
                env={},
            )
            self.assertEqual(code, 0)
            self.assertTrue(state_path.exists())

    def test_github_client_is_constructable(self):
        client = GitHubClient("token", "Solopass/bid-watch")
        self.assertEqual(client.repo, "Solopass/bid-watch")


if __name__ == "__main__":
    unittest.main()
