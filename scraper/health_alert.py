"""Alert when a scrape source stays in error for three or more days.

Reads data/status.json after the daily scrape. A source is broken only when
its status is "error". "skipped" and "ok" are not broken. Town-level rows
and each town's sources[] entries are both checked.

When last_success / last_error are not enough to know when failing started,
data/health_state.json records first_failed_at per source and clears it
when the source is ok or skipped again.

GitHub issues use GITHUB_TOKEN or GH_TOKEN. A failed API call is logged
and does not fail the workflow. This module does not open or comment on
new-bid issues.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
EASTERN = ZoneInfo("America/New_York")
THRESHOLD = timedelta(days=3)
ISSUE_TITLE = "Bid Watch: sources broken 3+ days"
ISSUE_LABEL = "source-health"
LABEL_COLOR = "B60205"
LABEL_DESCRIPTION = "One or more bid sources have been in error for 3 or more days"
ERROR_LIMIT = 200
STATUS_PATH = ROOT / "data" / "status.json"
STATE_PATH = ROOT / "data" / "health_state.json"

_TAG = re.compile(r"<[^>]+>")
_BROKEN_TAG = re.compile(r"<[^>]*$")
_SPACE = re.compile(r"\s+")


@dataclass
class SourceCheck:
    source_id: str
    name: str
    status: str
    message: str | None = None
    last_success: str | None = None
    last_error: str | None = None
    parent_last_success: str | None = None
    sibling_error_count: int = 0


@dataclass
class BrokenSource:
    source_id: str
    name: str
    broken_since: datetime
    days_broken: int
    message: str
    long_broken: bool


@dataclass
class AlertDecision:
    action: str
    comment: str | None = None
    sources: list[BrokenSource] = field(default_factory=list)


class GitHubError(Exception):
    """GitHub REST call failed."""


class GitHubClient:
    """Minimal GitHub REST client using only the standard library."""

    def __init__(self, token: str, repo: str, opener=None):
        self.token = token
        self.repo = repo
        self.opener = opener or urllib.request.urlopen

    def ensure_label(self) -> None:
        try:
            self._request("GET", f"/labels/{ISSUE_LABEL}")
            return
        except GitHubError as exc:
            if "404" not in str(exc):
                raise
        try:
            self._request(
                "POST",
                "/labels",
                {
                    "name": ISSUE_LABEL,
                    "color": LABEL_COLOR,
                    "description": LABEL_DESCRIPTION,
                },
            )
        except GitHubError as exc:
            if "422" not in str(exc):
                raise

    def find_open_alert_issue(self) -> dict | None:
        issues = self._request(
            "GET",
            f"/issues?labels={ISSUE_LABEL}&state=open&per_page=20",
        )
        if not isinstance(issues, list):
            return None
        for issue in issues:
            if issue.get("pull_request"):
                continue
            labels = {
                (label.get("name") if isinstance(label, dict) else label)
                for label in (issue.get("labels") or [])
            }
            if ISSUE_LABEL in labels or not labels:
                return issue
        return issues[0] if issues else None

    def create_issue(self, title: str, body: str) -> dict:
        return self._request(
            "POST",
            "/issues",
            {"title": title, "body": body, "labels": [ISSUE_LABEL]},
        )

    def update_issue(self, number: int, body: str) -> dict:
        return self._request(
            "PATCH",
            f"/issues/{number}",
            {"body": body, "labels": [ISSUE_LABEL]},
        )

    def comment(self, number: int, body: str) -> dict:
        return self._request("POST", f"/issues/{number}/comments", {"body": body})

    def close_issue(self, number: int) -> dict:
        return self._request("PATCH", f"/issues/{number}", {"state": "closed"})

    def _request(self, method: str, path: str, payload: dict | None = None):
        url = f"https://api.github.com/repos/{self.repo}{path}"
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "bid-watch-health-alert")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener(request) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            raise GitHubError(f"HTTP {exc.code} for {method} {path}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise GitHubError(f"{method} {path} failed: {exc}") from exc
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=EASTERN)
    return parsed.astimezone(EASTERN)


def format_et(value: datetime) -> str:
    local = value.astimezone(EASTERN)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    months = (
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    )
    return (
        f"{months[local.month - 1]} {local.day}, {local.year} "
        f"{hour}:{local.minute:02d} {suffix} ET"
    )


def days_broken(start: datetime, now: datetime) -> int:
    start = start.astimezone(EASTERN)
    now = now.astimezone(EASTERN)
    seconds = (now - start).total_seconds()
    if seconds < 0:
        return 0
    return int(seconds // 86400)


def is_long_broken(start: datetime, now: datetime) -> bool:
    return (now.astimezone(EASTERN) - start.astimezone(EASTERN)) >= THRESHOLD


def clean_error(message: str | None, limit: int = ERROR_LIMIT) -> str:
    if not message:
        return ""
    text = _TAG.sub(" ", message)
    text = _BROKEN_TAG.sub(" ", text)
    text = html.unescape(text)
    text = _SPACE.sub(" ", text).strip()
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def collect_sources(status: dict) -> list[SourceCheck]:
    """Every monitored source: statewide, feeds, towns, and town sources[]."""
    found: list[SourceCheck] = []
    for key, label in (("commbuys", "COMMBUYS"), ("central_register", "Central Register")):
        entry = status.get(key)
        if isinstance(entry, dict):
            found.append(_from_entry(key, label, entry))
    feeds = status.get("feeds") or {}
    if isinstance(feeds, dict):
        for key, entry in feeds.items():
            if not isinstance(entry, dict):
                continue
            label = entry.get("label") or key
            found.append(_from_entry(f"feed:{key}", str(label), entry))
    towns = status.get("towns") or {}
    if isinstance(towns, dict):
        for town, entry in towns.items():
            if not isinstance(entry, dict):
                continue
            found.append(_from_entry(f"town:{town}", str(town), entry))
            sources = entry.get("sources") or []
            error_siblings = sum(
                1
                for item in sources
                if isinstance(item, dict) and item.get("status") == "error"
            )
            for item in sources:
                if not isinstance(item, dict):
                    continue
                kind = item.get("type") or "source"
                url = item.get("url") or ""
                source_id = f"town:{town}|{kind}|{url}"
                name = f"{town} / {kind} / {url}"
                found.append(
                    SourceCheck(
                        source_id=source_id,
                        name=name,
                        status=item.get("status") or "",
                        message=item.get("message"),
                        parent_last_success=entry.get("last_success"),
                        sibling_error_count=error_siblings,
                    )
                )
    return found


def _from_entry(source_id: str, name: str, entry: dict) -> SourceCheck:
    return SourceCheck(
        source_id=source_id,
        name=name,
        status=entry.get("status") or "",
        message=entry.get("message"),
        last_success=entry.get("last_success"),
        last_error=entry.get("last_error"),
    )


def load_state(path: Path) -> dict:
    if not path.exists():
        return {"sources": {}, "alerted_source_ids": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"sources": {}, "alerted_source_ids": []}
    if not isinstance(payload, dict):
        return {"sources": {}, "alerted_source_ids": []}
    sources = payload.get("sources")
    if not isinstance(sources, dict):
        sources = {}
    alerted = payload.get("alerted_source_ids")
    if not isinstance(alerted, list):
        alerted = []
    return {"sources": sources, "alerted_source_ids": alerted}


def save_state(path: Path, state: dict, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated": now.astimezone(EASTERN).isoformat(timespec="seconds"),
        "alerted_source_ids": list(state.get("alerted_source_ids") or []),
        "sources": state.get("sources") or {},
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def update_health_state(
    checks: list[SourceCheck],
    state: dict,
    now: datetime,
) -> tuple[dict, list[BrokenSource]]:
    """Refresh first_failed_at and return currently broken sources."""
    previous = dict(state.get("sources") or {})
    next_sources: dict[str, dict] = {}
    broken: list[BrokenSource] = []
    for check in checks:
        if check.status != "error":
            continue
        start = failure_start(check, previous.get(check.source_id), now)
        next_sources[check.source_id] = {
            "first_failed_at": start.isoformat(timespec="seconds"),
            "name": check.name,
        }
        broken.append(
            BrokenSource(
                source_id=check.source_id,
                name=check.name,
                broken_since=start,
                days_broken=days_broken(start, now),
                message=clean_error(check.message),
                long_broken=is_long_broken(start, now),
            )
        )
    broken.sort(key=lambda item: (-item.days_broken, item.name.casefold()))
    new_state = {
        "sources": next_sources,
        "alerted_source_ids": list(state.get("alerted_source_ids") or []),
    }
    return new_state, broken


def failure_start(check: SourceCheck, prior: dict | None, now: datetime) -> datetime:
    """Earliest reliable time this error streak began."""
    last_success = parse_time(check.last_success)
    stored = parse_time((prior or {}).get("first_failed_at") if prior else None)
    last_error = parse_time(check.last_error)
    parent_success = parse_time(check.parent_last_success)
    candidates: list[datetime] = []

    if last_success is not None:
        candidates.append(last_success)
    if stored is not None and (last_success is None or stored > last_success):
        candidates.append(stored)
    if (
        last_success is None
        and stored is None
        and parent_success is not None
        and check.sibling_error_count == 1
    ):
        # Town sources[] have no timestamps. When this is the town's only
        # error source, the town last_success is the last time it worked.
        candidates.append(parent_success)
    if not candidates:
        if last_error is not None:
            candidates.append(last_error)
        else:
            candidates.append(now.astimezone(EASTERN))
    start = min(candidates)
    if start > now.astimezone(EASTERN):
        return now.astimezone(EASTERN)
    return start


def decide_alert(broken: list[BrokenSource], issue_open: bool) -> AlertDecision:
    if not broken:
        if issue_open:
            return AlertDecision(action="close", comment="All sources are ok again.")
        return AlertDecision(action="noop")
    long_broken = [item for item in broken if item.long_broken]
    if long_broken or issue_open:
        action = "update" if issue_open else "open"
        return AlertDecision(action=action, sources=broken)
    return AlertDecision(action="noop", sources=broken)


def render_body(
    broken: list[BrokenSource],
    now: datetime,
    run_url: str | None,
) -> str:
    lines = [
        "One or more scrape sources have been in error. "
        "`skipped` sources (human check, missing key, robots) are not listed.",
        "",
        f"Updated: {format_et(now)}",
    ]
    if run_url:
        lines.append(f"Run: {run_url}")
    lines.extend(
        [
            "",
            "| Source | Broken since (ET) | Days broken | Last error |",
            "| --- | --- | --- | --- |",
        ]
    )
    for item in broken:
        error = _escape_cell(item.message or "—")
        name = _escape_cell(item.name)
        lines.append(
            f"| {name} | {format_et(item.broken_since)} | {item.days_broken} | {error} |"
        )
    lines.append("")
    return "\n".join(lines)


def _escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def run_url_from_env(env: dict | None = None) -> str | None:
    env = env if env is not None else os.environ
    server = env.get("GITHUB_SERVER_URL") or "https://github.com"
    repo = env.get("GITHUB_REPOSITORY")
    run_id = env.get("GITHUB_RUN_ID")
    if repo and run_id:
        return f"{server.rstrip('/')}/{repo}/actions/runs/{run_id}"
    return None


def apply_decision(
    client: GitHubClient,
    decision: AlertDecision,
    body: str,
    previous_ids: list[str],
) -> None:
    if decision.action == "noop":
        print("No source-health issue change.")
        return
    client.ensure_label()
    existing = client.find_open_alert_issue()
    current_ids = [item.source_id for item in decision.sources]
    if decision.action == "close":
        if existing is None:
            print("No open source-health issue to close.")
            return
        number = int(existing["number"])
        client.comment(number, decision.comment or "All sources are ok again.")
        client.close_issue(number)
        print(f"Closed source-health issue #{number}")
        return
    if existing is None:
        created = client.create_issue(ISSUE_TITLE, body)
        number = created.get("number") if isinstance(created, dict) else "?"
        print(f"Opened source-health issue #{number}")
        return
    number = int(existing["number"])
    client.update_issue(number, body)
    print(f"Updated source-health issue #{number}")
    if set(current_ids) != set(previous_ids):
        client.comment(
            number,
            "The set of broken sources changed. See the issue body for the current table.",
        )
        print(f"Commented on source-health issue #{number} because the broken set changed")


def run(
    status_path: Path = STATUS_PATH,
    state_path: Path = STATE_PATH,
    now: datetime | None = None,
    client: GitHubClient | None = None,
    env: dict | None = None,
) -> int:
    env = env if env is not None else os.environ
    if not status_path.exists():
        print(f"Warning: {status_path} is missing; skipped the source-health alert.")
        return 0
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Warning: could not read {status_path}: {exc}")
        return 0
    if not isinstance(status, dict):
        print(f"Warning: {status_path} is not an object; skipped the source-health alert.")
        return 0

    now = now or parse_time(status.get("updated")) or datetime.now(EASTERN)
    if now.tzinfo is None:
        now = now.replace(tzinfo=EASTERN)
    else:
        now = now.astimezone(EASTERN)

    checks = collect_sources(status)
    state = load_state(state_path)
    previous_ids = list(state.get("alerted_source_ids") or [])
    state, broken = update_health_state(checks, state, now)
    # Persist failure start before talking to GitHub so a later API error
    # still leaves the state file ready to commit.
    save_state(state_path, state, now)

    token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN")
    repo = env.get("GITHUB_REPOSITORY")
    if client is None:
        if not token or not repo:
            print("GITHUB_TOKEN or GITHUB_REPOSITORY is not set; wrote health state and skipped GitHub.")
            return 0
        client = GitHubClient(token, repo)

    try:
        existing = client.find_open_alert_issue()
        decision = decide_alert(broken, issue_open=existing is not None)
        body = render_body(broken, now, run_url_from_env(env))
        apply_decision(client, decision, body, previous_ids)
        if decision.action == "close":
            state["alerted_source_ids"] = []
        elif decision.action in {"open", "update"}:
            state["alerted_source_ids"] = [item.source_id for item in broken]
        save_state(state_path, state, now)
    except GitHubError as exc:
        print(f"Warning: source-health GitHub API call failed: {exc}")
        return 0
    except Exception as exc:  # keep the scrape workflow green
        print(f"Warning: source-health alert failed: {exc}")
        return 0
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Warning: source-health alert failed: {exc}", file=sys.stderr)
        raise SystemExit(0)
