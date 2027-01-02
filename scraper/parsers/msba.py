"""MSBA estimated bid dates.

The capital-planning page links a monthly PDF. Rows are upcoming school
building projects (a pipeline), not open bids. Only a district whose name
is exactly one of the covered towns is kept. "North Andover" is not Dover
and not Andover.
"""

from __future__ import annotations

import re
from urllib.parse import quote, urljoin

from scraper.pdftext import pdf_to_text

_PDF_LINK = re.compile(
    r'href="([^"]*(?:Estimated_Bid_Dates(?:_[^"]+)?|Estimated_Bid_Dates)\.pdf)"',
    re.IGNORECASE,
)
_CURRENT_PDF = re.compile(r'href="([^"]*Estimated_Bid_Dates\.pdf)"', re.IGNORECASE)
_LEGACY_PDF = re.compile(r'href="([^"]*Estimated_Bid_Dates_[^"]+\.pdf)"', re.IGNORECASE)
_ROW = re.compile(
    r"^(?P<district>.+?)\s*(?P<school>MHS|K-8|ES|MS|HS)\s*"
    r"(?P<enroll>[\d,]+)\s*"
    r"(?P<ptype>Add/Reno|New)\s*"
    r"\$\s*(?P<budget>[\d,.]+)\s*"
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+"
    r"(?P<start>\d{1,2}/\d{1,2}/\d{2})\s*"
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+"
    r"(?P<finish>\d{1,2}/\d{1,2}/\d{2})\s*"
    r"\$\s*(?P<construction>[\d,.]+)\s*"
    r"(?P<notes>.*?)$"
)
_SCHOOL = {
    "ES": "elementary school",
    "MS": "middle school",
    "HS": "high school",
    "MHS": "middle/high school",
    "K-8": "K-8 school",
}
_NOTE_CONT = re.compile(r"(?i)^(?:GMP|NTP|targeted\b)")
_MONTH_YEAR = re.compile(
    r"(?i)\b(January|February|March|April|May|June|July|August|September|October|November|December)(\d{4})\b"
)
_HEADER = re.compile(r"(?i)^district\s*school")
_STOP = re.compile(r"(?i)^(?:total|qtr\b|construction manager|design bid|appendix\b)")


class ParseError(Exception):
    pass


def latest_bid_schedule_url(html: str, page_url: str) -> str | None:
    current = [urljoin(page_url, href) for href in _CURRENT_PDF.findall(html or "")]
    if current:
        return current[-1]
    legacy = [urljoin(page_url, href) for href in _LEGACY_PDF.findall(html or "")]
    if legacy:
        return legacy[-1]
    links = [urljoin(page_url, href) for href in _PDF_LINK.findall(html or "")]
    if not links:
        return None
    return links[-1]


def parse_bid_schedule(
    pdf_bytes: bytes,
    pdf_url: str,
    page_url: str,
    town_regions: dict[str, str],
) -> list[dict]:
    if not pdf_bytes.startswith(b"%PDF"):
        raise ParseError("MSBA estimated bid schedule was not a PDF")
    text = pdf_to_text(pdf_bytes)
    rows = list(iter_schedule_rows(text))
    if not rows:
        raise ParseError("MSBA estimated bid schedule had no readable project rows")
    return parse_bid_schedule_text(text, pdf_url, page_url, town_regions)


def parse_bid_schedule_text(
    text: str,
    pdf_url: str,
    page_url: str,
    town_regions: dict[str, str],
) -> list[dict]:
    regions = {name.casefold(): (name, region) for name, region in town_regions.items()}
    items = []
    seen = set()
    for row in iter_schedule_rows(text):
        district = row["district"]
        place = regions.get(district.casefold())
        if not place:
            continue
        town, region = place
        school = row["school"]
        project_type = "addition/renovation" if row["ptype"] == "Add/Reno" else "new"
        start = _short_date(row["start"])
        notes = _notes(row["notes"])
        key = (town.casefold(), school, row["enroll"], row["ptype"])
        if key in seen:
            continue
        seen.add(key)
        slug = quote(f"{town}-{school}-{row['enroll']}-{row['ptype']}", safe="")
        label = _SCHOOL.get(school, school)
        items.append(
            {
                "town": town,
                "region": region,
                "source": "msba",
                "kind": "upcoming",
                "title": f"{town} {label} — {project_type} (MSBA estimated bid)",
                "bid_number": f"MSBA {town} {school} {row['enroll']} {row['ptype']}",
                "category": notes or "MSBA capital pipeline",
                "posted_date": None,
                "due": start,
                "url": f"{pdf_url}#{slug}",
                "source_url": page_url,
            }
        )
    return items


def iter_schedule_rows(text: str):
    pending = ""
    last = None
    for raw_line in (text or "").splitlines():
        line = _normalize_line(raw_line)
        if not line:
            continue
        if _HEADER.match(line) or _STOP.match(line):
            if last:
                yield last
                last = None
            pending = ""
            continue
        if last and _NOTE_CONT.match(line) and not _ROW.match(line):
            last["notes"] = f"{last['notes']} {line}".strip()
            continue
        candidate = f"{pending} {line}".strip() if pending else line
        match = _ROW.match(candidate)
        if match:
            if last:
                yield last
            last = match.groupdict()
            last["district"] = last["district"].strip()
            pending = ""
            continue
        if last and not pending and _NOTE_CONT.match(line):
            last["notes"] = f"{last['notes']} {line}".strip()
            continue
        pending = candidate
        if len(pending) > 400:
            pending = ""
    if last:
        yield last


def _looks_like_row_start(line: str) -> bool:
    return bool(re.match(r"^[A-Za-z].{0,40}$", line) and not _NOTE_CONT.match(line))


def _normalize_line(value: str) -> str:
    text = re.sub(r"[ \t]+", " ", value or "").strip()
    text = _MONTH_YEAR.sub(r"\1 \2", text)
    return text


def _short_date(value: str) -> str | None:
    month, day, year = value.split("/")
    full_year = 2000 + int(year)
    if not (1 <= int(month) <= 12 and 1 <= int(day) <= 31 and 2020 <= full_year <= 2100):
        return None
    return f"{full_year:04d}-{int(month):02d}-{int(day):02d}"


def _notes(value: str) -> str:
    text = re.sub(r"\s+", " ", value or "").strip(" .")
    text = _MONTH_YEAR.sub(r"\1 \2", text)
    text = text.replace("targeted:", "targeted")
    if text.lower().startswith("gmp"):
        return "GMP " + text[3:].strip()
    if text.lower().startswith("ntp"):
        return "NTP " + text[3:].strip()
    return text
