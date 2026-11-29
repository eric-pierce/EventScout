"""Splitting page text into sections, so the LLM only re-reads the parts of a listing page that changed.

Section boundaries depend on the text itself rather than on position: when yesterday's event drops off the top of a
calendar, only the sections around it change and every other section is still found in the extraction cache.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import urlparse

MIN_SECTION, MAX_SECTION, CONTEXT_CHARS = 1000, 3000, 300

_LINK_TARGET = re.compile(r"<(https?://[^>\s]+)>")
_REF = re.compile(r"<#([0-9a-f]{7,40})>")


def shorten_links(text: str) -> tuple[str, dict[str, str]]:
    """Replace link targets with short codes; links are often over half of a listing page's text. A code depends only
    on its URL, so the shortened text is the same from one day to the next."""
    refs: dict[str, str] = {}

    def sub(m: re.Match) -> str:
        digest = hashlib.sha1(m.group(1).encode()).hexdigest()
        n = 7
        while refs.setdefault(digest[:n], m.group(1)) != m.group(1):
            n += 1
        return f"<#{digest[:n]}>"

    return _LINK_TARGET.sub(sub, text), refs


def resolve_link(url: str | None, refs: dict[str, str]) -> str | None:
    """Turn a code the LLM returned back into its URL. Unknown codes become None; real URLs pass through."""
    if not url:
        return None
    code = url.strip().strip("<>")
    return refs.get(code[1:]) if code.startswith("#") else url


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MON = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?"
        r"|nov(?:ember)?|dec(?:ember)?)")
_MONTH_DAY = re.compile(rf"\b{_MON}\.?\s+(\d{{1,2}})(?!\d)(?:st|nd|rd|th)?(?:,?\s+(\d{{4}})\b)?", re.I)
_DAY_MONTH = re.compile(rf"(?<![\d:])(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON}\b\.?(?:,?\s+(\d{{4}})\b)?", re.I)
_MONTH_YEAR = re.compile(rf"\b{_MON}\.?,?\s+(\d{{4}})\b", re.I)
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})")
_NUMERIC = re.compile(r"(?<![\d.$/])(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{4}|\d{2}))?(?![\d/])")

_TIME = re.compile(r"\b\d{1,2}(?::\d{2})?\s*[ap]\.?m\b|\b\d{1,2}:\d{2}\b", re.I)
_DAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?"
# Wording whose meaning depends on the day the page is read.
_RELATIVE_LINE = re.compile(
    rf"^\W*(?:today|tonight|tomorrow|this\s+(?:week|weekend|evening|{_DAY})|next\s+(?:week|{_DAY}))\b"
    rf"|^\W*in\s+\d+\s+days?\b", re.I | re.M)
_RECURRING = re.compile(rf"^\W*(?:every|weekly|{_DAY}s)\b|\b(?:every|each)\s+{_DAY}\b", re.I | re.M)
_WEEKDAY_LINE = re.compile(rf"^\W*{_DAY}\b", re.I)
_RELATIVE_URL = re.compile(r"(?:^|[/=])(?:today|tonight|tomorrow)(?:$|[/&])", re.I)  # /events/concerts/today
# "(in 6 days)" printed beside a full date changes daily without saying anything new.
_COUNTDOWN = re.compile(r"\((?:in|starts in) \d+ (?:days?|hours?)\)", re.I)


def _day(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _without_year(m: int, d: int, today: date) -> date | None:
    """The occurrence nearest the present: up to two months back, otherwise ahead."""
    for year in (today.year - 1, today.year, today.year + 1):
        day = _day(year, m, d)
        if day and day >= today - timedelta(days=60):
            return day
    return None


def _month(name: str) -> int:
    return _MONTHS.index(name[:3].lower()) + 1


def find_dates(text: str, today: date) -> tuple[list[date], list[date]]:
    """(written-out dates, dates that only might be dates, such as 12/31 or "December 2026")."""
    sure: list[date | None] = []
    for mon, d, y in _MONTH_DAY.findall(text):
        sure.append(_day(int(y), _month(mon), int(d)) if y else _without_year(_month(mon), int(d), today))
    for d, mon, y in _DAY_MONTH.findall(text):
        sure.append(_day(int(y), _month(mon), int(d)) if y else _without_year(_month(mon), int(d), today))
    sure += [_day(int(y), int(m), int(d)) for y, m, d in _ISO.findall(text)]
    maybe: list[date | None] = [_day(int(y), _month(mon), 1) for mon, y in _MONTH_YEAR.findall(text)]
    for m, d, y in _NUMERIC.findall(text):
        if y:
            maybe.append(_day(int(y) + (2000 if len(y) == 2 else 0), int(m), int(d)))
        else:
            maybe.append(_without_year(int(m), int(d), today))
    return [d for d in sure if d], [d for d in maybe if d]


def _is_date_heading(line: str) -> bool:
    return len(line) <= 60 and bool(_MONTH_DAY.search(line) or _DAY_MONTH.search(line) or _ISO.search(line))


def _weekday_without_date(lines: list[str]) -> bool:
    """A line like "Saturday 8pm" with no date on it or beside it: which Saturday depends on when it's read."""
    for i, line in enumerate(lines):
        if _WEEKDAY_LINE.match(line):
            near = " ".join(lines[max(0, i - 1): i + 2])
            if not (_MONTH_DAY.search(near) or _DAY_MONTH.search(near) or _ISO.search(near) or _NUMERIC.search(near)):
                return True
    return False


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

@dataclass
class Section:
    index: int
    text: str
    before: str = ""   # a little text from either side, so an event cut by the boundary can still be read whole
    after: str = ""
    title: str = ""    # the page's first line
    heading: str = ""  # the last date heading above this section

    @property
    def surroundings(self) -> str:
        return "\n".join(p for p in (self.heading, self.before, self.text, self.after) if p)

    def refresh(self, page_url: str, today: date) -> str:
        """How long a reading of this section stays right: "day" or "week" if the same text would mean other dates
        later (so it's read again then), "" if it doesn't depend on when it's read."""
        parsed = urlparse(page_url)
        if _RELATIVE_URL.search(parsed.path) or _RELATIVE_URL.search(parsed.query):
            return "day"
        text = self.surroundings
        lines = text.splitlines()
        sure, _ = find_dates(text, today)
        relative = bool(_RELATIVE_LINE.search(text)) or _weekday_without_date(lines)
        recurring = bool(_RECURRING.search(text))
        times = len(_TIME.findall(text))
        if not sure:
            return "day" if times or relative or recurring else ""
        headings = any(_is_date_heading(line) for line in lines)
        # Many times but few dates, and no date headings: most entries here aren't dated by the text itself.
        if relative or (not headings and (recurring or times > 3 * len(sure))):
            return "day"
        # Dated entries that also mention a regular night ("Every Wednesday we host..."): look again each week.
        return "week" if recurring else ""

    def all_after(self, until: date, page_url: str, today: date) -> bool:
        """Is everything here dated later than the search window? Such sections wait until they're near enough."""
        sure, maybe = find_dates(self.surroundings, today)
        if not sure or self.refresh(page_url, today):
            return False
        return min(sure + maybe) > until

    def cache_key(self, page_url: str, today: date) -> str:
        year, week, _ = today.isocalendar()
        period = {"day": today.isoformat(), "week": f"{year}-W{week}", "": ""}[self.refresh(page_url, today)]
        blob = "\x1f".join(("section-1", page_url, period, self.title, self.heading, self.before, self.text, self.after))
        return hashlib.sha1(_COUNTDOWN.sub("", blob).encode()).hexdigest()


def _is_boundary(line: str) -> bool:
    return len(line) > 15 and hashlib.sha1(line.encode()).digest()[0] % 8 == 0


def split_sections(text: str) -> list[Section]:
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    groups: list[list[str]] = [[]]
    size = 0
    for line in lines:
        if groups[-1] and (size + len(line) > MAX_SECTION or (size >= MIN_SECTION and _is_boundary(line))):
            groups.append([])
            size = 0
        # A single enormous line (a page with no line breaks) is cut to fit.
        while len(line) > MAX_SECTION:
            groups[-1].append(line[:MAX_SECTION])
            groups.append([])
            line = line[MAX_SECTION:]
        groups[-1].append(line)
        size += len(line) + 1
    texts = ["\n".join(g) for g in groups if g]
    sections, heading = [], ""
    for i, body in enumerate(texts):
        before = texts[i - 1][-CONTEXT_CHARS:].split("\n", 1)[-1] if i else ""
        after = texts[i + 1][:CONTEXT_CHARS].rsplit("\n", 1)[0] if i + 1 < len(texts) else ""
        sections.append(Section(i, body, before, after, lines[0][:100], heading))
        headings = [line for line in body.splitlines() if _is_date_heading(line)]
        heading = headings[-1] if headings else heading
    return sections
