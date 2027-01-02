"""MassDevelopment RFPs and RFQs.

Older pages pair an h5 heading with the following PDF. The current page
starts each posting at an h3 inside ``main.page-content``. Continuation
sections and a separate buttons section belong to the posting above them.
"""

from __future__ import annotations

import re
from html import unescape
from urllib.parse import quote, urljoin

from scraper.dates import parse_when

_MAIN = re.compile(
    r'<main\b[^>]*class="[^"]*page-content[^"]*"[^>]*>([\s\S]*?)</main>',
    re.IGNORECASE,
)
_H5_SECTION = re.compile(
    r"<h5[^>]*>([\s\S]*?)</h5>([\s\S]*?)(?=<h5\b|</main>|$)",
    re.IGNORECASE,
)
_H3_SPLIT = re.compile(r"(<h3\b[^>]*>[\s\S]*?</h3>)", re.IGNORECASE)
_PDF = re.compile(r'href="([^"]+\.pdf[^"]*)"', re.IGNORECASE)
_PROJECT = re.compile(r"(?i)project no\.?\s*([A-Z0-9][A-Z0-9-]*)")
_TAG = re.compile(r"<[^>]+>")
_ANCHOR = re.compile(r'(?is)<a\b([^>]*)>(.*?)</a>')
_HREF = re.compile(r'(?i)\bhref="([^"]+)"')
_NO_POSTINGS = re.compile(
    r"(?i)(?:there are )?(?:currently )?no (?:open |current )?(?:rfps?|rfqs?|solicitations?|postings?|bids?)"
    r"|no (?:rfps?|rfqs?|solicitations?) (?:are )?(?:currently )?(?:posted|available|open)"
)
_DEADLINE = re.compile(
    r"(?is)(?:bids?|proposals?|responses?|qualifications|statements| submissions?)"
    r".{0,40}?\b(?:are |is |must be )?due\b"
    r"|(?:submission|proposal|bid) deadline"
    r"|due no later than"
    r"|due by"
)
_SKIP_DATE = re.compile(
    r"(?i)\b(?:available|availability|pre-bid|site visit|questions?|complete(?:d|ion)?|"
    r"commence|notice to proceed)\b"
)
_CLOCK_THEN_DATE = re.compile(
    r"(?i)(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?"
    r"(?:\s+on)?\s+(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+)?"
    r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})"
)
_ADDENDUM = re.compile(r"(?i)addend")
_FORM = re.compile(r"(?i)(?:docs\.google\.com/forms|/forms/|mailto:)")


class ParseError(Exception):
    pass


def parse_massdevelopment(html: str, page_url: str) -> list[dict]:
    main = _main_html(html)
    current = _parse_h3_postings(main, page_url) if main else []
    if current:
        return current
    legacy = _parse_h5_postings(html, page_url)
    if legacy:
        return legacy
    blob = _text(main or html)
    if _NO_POSTINGS.search(blob):
        return []
    raise ParseError("MassDevelopment RFP page had no posting headings")


def _main_html(html: str) -> str:
    match = _MAIN.search(html or "")
    return match.group(1) if match else ""


def _parse_h3_postings(main: str, page_url: str) -> list[dict]:
    parts = _H3_SPLIT.split(main)
    items = []
    index = 1
    while index < len(parts):
        heading = parts[index]
        rest = parts[index + 1] if index + 1 < len(parts) else ""
        title = _text(heading)
        if title:
            items.append(_item(title, rest, page_url))
        index += 2
    return items


def _parse_h5_postings(html: str, page_url: str) -> list[dict]:
    if "<h5" not in html.lower():
        return []
    items = []
    for heading, rest in _H5_SECTION.findall(html):
        title = _text(heading)
        if not title:
            continue
        items.append(_item(title, rest, page_url))
    return items


def _item(title: str, rest: str, page_url: str) -> dict:
    blob = f"{title} {_text(rest)}"
    project = _PROJECT.search(blob)
    pdf = _primary_pdf(rest)
    if pdf:
        url = urljoin(page_url, unescape(pdf))
    else:
        url = _listing_fragment(page_url, project.group(1) if project else title)
    return {
        "town": "MassDevelopment",
        "region": "Statewide agency",
        "source": "massdevelopment",
        "kind": "open",
        "title": title,
        "bid_number": project.group(1) if project else None,
        "category": "MassDevelopment",
        "posted_date": None,
        "due": _due_from_deadline(blob),
        "url": url,
        "source_url": page_url,
    }


def _primary_pdf(rest: str) -> str | None:
    chosen = None
    for match in _ANCHOR.finditer(rest or ""):
        attrs, label = match.group(1), _text(match.group(2))
        href_match = _HREF.search(attrs)
        if not href_match:
            continue
        href = unescape(href_match.group(1))
        if _FORM.search(href) or href.lower().startswith("mailto:"):
            continue
        if not _PDF.search(f'href="{href}"'):
            continue
        if _ADDENDUM.search(href) or _ADDENDUM.search(label):
            continue
        chosen = href
        break
    if chosen:
        return chosen
    for href in _PDF.findall(rest or ""):
        cleaned = unescape(href)
        if _ADDENDUM.search(cleaned) or _FORM.search(cleaned):
            continue
        return cleaned
    return None


def _listing_fragment(page_url: str, token: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (token or "").casefold()).strip("-") or "posting"
    base = page_url.split("#", 1)[0]
    return f"{base}#{quote(slug, safe='-')}"


def _due_from_deadline(blob: str) -> str | None:
    if not blob:
        return None
    protected = re.sub(r"(?i)\b([ap])\.\s*m\.", r"\1m", blob)
    for sentence in re.split(r"(?<=[.!?])\s+", protected):
        if not _DEADLINE.search(sentence):
            continue
        if _SKIP_DATE.search(sentence) and not re.search(r"(?i)\b(?:bids?|proposals?|responses?)\b.{0,40}\bdue\b", sentence):
            continue
        parsed = _parse_deadline_sentence(sentence)
        if parsed:
            return parsed
    return None


def _parse_deadline_sentence(sentence: str) -> str | None:
    clock_first = _CLOCK_THEN_DATE.search(sentence)
    if clock_first:
        hour, minute, ampm, month, day, year = clock_first.groups()
        rebuilt = f"{month} {int(day)}, {year} at {int(hour)}:{minute or '00'} {ampm.upper()}M"
        parsed = parse_when(rebuilt)
        if parsed:
            return parsed
    spoken = re.sub(r"(?i)\b([ap])\.\s*m\.", r"\1m", sentence)
    spoken = re.sub(r"(?i)\bon\b", " ", spoken)
    return parse_when(spoken)


def _text(value: str) -> str:
    cleaned = _TAG.sub(" ", value or "")
    return re.sub(r"\s+", " ", unescape(cleaned).replace("\xa0", " ")).strip()
