"""Reading pages with the LLM: only changed sections are sent, and nothing is lost or mis-dated by the cache."""

import re
from datetime import date, datetime, timedelta

from eventscout.db import Database
from eventscout.discovery import _recent_rejects, discover_sources
from eventscout.llm.base import LLM
from eventscout.models import RawEvent
from eventscout.pagetext import find_dates, resolve_link, shorten_links, split_sections
from eventscout.pipeline import Service
from eventscout.tasks import extract_events, html_to_text

from conftest import TZ, FakeLLM, at

TODAY = datetime(2026, 11, 28, 6, tzinfo=TZ)
URL = "https://venue.example/events"


def listing(first: int, last: int) -> str:
    """A venue calendar with one show a day: show N is N days after Nov 28."""
    out = ["The Venue | Calendar"]
    for n in range(first, last):
        day = date(2026, 11, 28) + timedelta(days=n)
        out += [f"Show {n} <https://venue.example/e/{n}-{'x' * 60}>", day.strftime("%B %-d, %Y"), "8:00 PM",
                f"An evening with performer number {n}, doors an hour before. $1{n % 10} at the door."]
    return "\n".join(out)


class ReaderLLM(LLM):
    """Really reads the prompt: returns the shows whose title is in a section's own text."""

    name = "reader"

    def __init__(self):
        super().__init__()
        self.prompts: list[str] = []

    def json(self, *, system, user, schema, task):
        self.prompts.append(user)
        events, section, own, pending = [], 0, True, None
        for line in user.split("<page>\n", 1)[1].splitlines():
            if m := re.match(r"=== section (\d+) ===", line):
                section, own = int(m.group(1)), True
            elif line in ("(before)", "(after)"):
                own = False
            elif line in ("(end before)", "(end after)"):
                own = True
            elif m := re.match(r"(Show \d+) <(#\w+)>$", line):  # its date may be in the next section or in (after)
                pending = {"section": section, "title": m.group(1), "url": m.group(2), "all_day": False} if own else None
            elif pending and re.match(r"\w+ \d+, \d{4}$", line):
                start = datetime.strptime(line, "%B %d, %Y").strftime("%Y-%m-%dT20:00")
                events.append(pending | {"start": start})
                pending = None
        return {"events": events}


def test_links_are_shortened_and_restored():
    text = "A <https://x.example/a?b=1>\nB <https://x.example/b>\nA again <https://x.example/a?b=1>"
    compact, refs = shorten_links(text)
    assert "https" not in compact and len(refs) == 2
    code = re.search(r"A <(#\w+)>", compact).group(1)
    assert resolve_link(code, refs) == resolve_link(f"<{code}>", refs) == "https://x.example/a?b=1"
    assert resolve_link("#0000000", refs) is None and resolve_link("https://y.example/", refs) == "https://y.example/"
    assert shorten_links("new line\n" + text)[0].endswith(compact)  # codes don't depend on position


def test_noise_links_are_dropped_from_page_text():
    html = """<a href="/cdn-cgi/l/email-protection#abc123">[email protected]</a>
      <a href="https://www.google.com/calendar/event?action=TEMPLATE&text=x">Google Calendar</a>
      <a href="/e/1?format=ical">ICS</a> <a href="http://maps.google.com?q=1353 Cambridge Street, Cambridge">(map)</a>
      <a href="/e/1">Jazz Night</a>"""
    text = html_to_text(html, URL)
    assert "email" not in text and "google.com" not in text and "ical" not in text
    assert "1353 Cambridge Street, Cambridge" in text and "Jazz Night <https://venue.example/e/1>" in text
    assert html_to_text(html.replace("abc123", "fff999"), URL) == text  # Cloudflare's codes change on every load


def test_only_changed_sections_are_read_again(cfg):
    db, llm = Database(cfg.database, cfg.home.timezone), ReaderLLM()
    first = extract_events(llm, cfg, listing(0, 120), URL, TODAY, db=db)
    assert sorted(e.title for e in first) == sorted(f"Show {n}" for n in range(120))  # nothing lost at the boundaries
    assert all(e.url.startswith(f"https://venue.example/e/{e.title.split()[1]}-") for e in first)
    sent = sum(map(len, llm.prompts))

    # Next day: one show has passed, one has been added at the end.
    llm.prompts.clear()
    second = extract_events(llm, cfg, listing(1, 121), URL, TODAY + timedelta(days=1), db=db)
    assert {f"Show {n}" for n in range(1, 121)} <= {e.title for e in second}
    assert sum(map(len, llm.prompts)) < sent / 3

    llm.prompts.clear()
    extract_events(llm, cfg, listing(1, 121), URL, TODAY + timedelta(days=2), db=db)
    assert llm.prompts == []


def test_a_section_read_alone_comes_with_the_text_around_it(cfg):
    """Some pages print the date above the title, so a boundary between them must not lose the date."""
    db, llm = Database(cfg.database, cfg.home.timezone), ReaderLLM()
    page = listing(0, 60)
    sections = split_sections(shorten_links(page)[0])
    extract_events(llm, cfg, page, URL, TODAY, db=db)
    with db.conn() as c:  # forget one section from the middle
        c.execute("DELETE FROM extraction_cache WHERE key = %s", (sections[3].cache_key(URL, TODAY.date()),))
    llm.prompts.clear()
    extract_events(llm, cfg, page, URL, TODAY, db=db)
    [prompt] = llm.prompts
    assert f"(before)\n{sections[3].before}\n(end before)" in prompt and f"(after)\n{sections[3].after}" in prompt
    assert f"(date heading) {sections[3].heading}" in prompt
    assert sections[3].before.splitlines()[-1] == sections[2].text.splitlines()[-1]


def test_a_huge_page_is_finished_over_several_runs(cfg):
    db, llm = Database(cfg.database, cfg.home.timezone), ReaderLLM()
    cfg.fetch.max_llm_chunks_per_page, cfg.llm.extract_chunk_chars = 1, 5000
    counts = [len(extract_events(llm, cfg, listing(0, 120), URL, TODAY, db=db)) for _ in range(6)]
    assert counts[0] < 120 and counts == sorted(counts) and counts[-1] == 120


def test_an_edited_event_is_read_again(cfg):
    db, llm = Database(cfg.database, cfg.home.timezone), ReaderLLM()
    page = listing(0, 60)
    extract_events(llm, cfg, page, URL, TODAY, db=db)
    moved = page.replace("December 20, 2026", "December 21, 2026")
    events = extract_events(llm, cfg, moved, URL, TODAY, db=db)
    assert {e.start.date() for e in events if e.title == "Show 22"} == {date(2026, 12, 21)}


def test_sections_past_the_search_window_wait(cfg):
    db, llm = Database(cfg.database, cfg.home.timezone), ReaderLLM()
    window_end = TODAY + timedelta(days=21)
    events = extract_events(llm, cfg, listing(0, 120), URL, TODAY, db=db, until=window_end)
    in_window = {f"Show {n}" for n in range(22)}
    assert in_window <= {e.title for e in events} and len(events) < 50
    # As the window moves on, the waiting sections get read: every show appears in time.
    for days in range(1, 60):
        now = TODAY + timedelta(days=days)
        got = {e.title for e in extract_events(llm, cfg, listing(days, 120), URL, now, db=db, until=now + timedelta(days=21))}
        assert {f"Show {n}" for n in range(days, days + 22)} <= got


def test_undated_listings_are_read_every_day():
    daily = split_sections("Tonight\nTrivia <#abc1234>\n8:00 PM The Burren\nJazz <#abc1235>\n9 PM Wally's")[0]
    assert daily.cache_key(URL, date(2026, 11, 28)) != daily.cache_key(URL, date(2026, 11, 29))
    for text in ("Trivia every Tuesday 8pm", "Saturday 8pm\nOpen mic", "Doors 7pm\nOpen mic"):
        assert split_sections(text)[0].refresh(URL, TODAY.date()) == "day", text
    dated = split_sections("Saturday, November 28, 2026\nJazz Night\n8:00 PM")[0]
    assert dated.refresh(URL, TODAY.date()) == ""
    assert dated.refresh("https://do617.com/events/concerts/today", TODAY.date()) == "day"
    assert split_sections("About us\nWe are a venue.")[0].refresh(URL, TODAY.date()) == ""  # nothing to date
    assert dated.refresh("https://news.example/p/things-to-do-this-weekend", TODAY.date()) == ""  # a post, not a live page
    series = split_sections("Wednesday, December 2, 2026\nThe Fringe\n8:00 PM\nEvery Wednesday at the club")[0]
    assert series.refresh(URL, TODAY.date()) == "week"
    # A countdown printed beside the date doesn't make a section new.
    a, b = (split_sections(f"Sat, Dec 5, 2026 (in {n} days)\nYard sale")[0] for n in (6, 5))
    assert a.cache_key(URL, date(2026, 11, 29)) == b.cache_key(URL, date(2026, 11, 30))


def test_sections_with_any_near_date_are_never_skipped():
    today, until = TODAY.date(), (TODAY + timedelta(days=21)).date()
    late = lambda text: split_sections(text)[0].all_after(until, URL, today)  # noqa: E731
    assert late("Saturday, January 30, 2027\nJazz\n8pm")
    for text in ("January 30, 2027 Jazz\nDec 3 Blues", "Jan 30 Jazz\n12/4 Blues", "Opens Jan 30\nEvery Tuesday trivia",
                 "Season runs through May 2, 2027", "Dec 2027 gala\nDecember 2026 shows", "Jan 30\n12.05 Blues 8pm"):
        assert late(text) == (text == "Season runs through May 2, 2027"), text
    assert find_dates("Sat Jan 2", today)[0] == [date(2027, 1, 2)]  # no year: the next one
    assert find_dates("Nov 20", today)[0] == [date(2026, 11, 20)]   # recently past stays past


def _enrich_service(cfg, monkeypatch, pages):
    cfg.report.enrich_per_run, cfg.report.images_per_run = 5, 0
    fetched = []

    class Page:
        def __init__(self, url):
            self.url, self.text, self.is_html = url, pages[url], True

    def get(self, url, **kw):
        fetched.append(url)
        return Page(url)

    monkeypatch.setattr("eventscout.http.Fetcher.get", get)
    svc = Service(cfg)
    svc._llm = FakeLLM()
    return svc, fetched


def test_enrichment_reads_each_page_once(cfg, fake_adapter, monkeypatch):
    page = "https://venue.example/jazz"
    fake_adapter.events = [RawEvent(title="Jazz Night", start=at(d, 21), url=page, time_known=False) for d in (1, 8)]
    svc, fetched = _enrich_service(cfg, monkeypatch, {page: "<p>Jazz Night. $20 at the door. Also: Other Show</p>"})
    svc._llm.details = [{"id": i, "start": at(d, 21).strftime("%Y-%m-%dT21:00"), "price_min": 20} for i, d in enumerate((1, 8))]
    svc.run()
    assert fetched.count(page) == 1 and svc._llm.calls.count("enrich") == 1 and "extract" not in svc._llm.calls
    evs = svc.db.upcoming_events(at(-1), at(20))
    assert [(e.price_min, e.time_known, e.start.hour) for e in evs] == [(20, True, 21)] * 2


def test_enrichment_skips_listing_pages_and_wrong_dates(cfg, fake_adapter, monkeypatch):
    listing_url = cfg.sources[0].url
    page = "https://venue.example/blues"
    fake_adapter.events = [RawEvent(title="Jazz Night", start=at(1, 21), url=listing_url),
                           RawEvent(title="Jazz Brunch", start=at(2, 11), url=page)]
    svc, fetched = _enrich_service(cfg, monkeypatch, {page: "<p>Jazz Brunch another day</p>"})
    svc._llm.details = [{"id": 0, "start": at(5, 11).strftime("%Y-%m-%dT11:00"), "price_min": 99}]
    svc.run()
    assert listing_url not in fetched and svc._llm.calls.count("enrich") == 1
    assert all(e.price_min is None for e in svc.db.upcoming_events(at(-1), at(20)))


def test_rejected_sites_are_not_tried_again(cfg, monkeypatch):
    db = Database(cfg.database, cfg.home.timezone)
    seen = []

    def fake_find(llm, ctx, known, log_lines, *, focus=None, turned_down=None):
        seen.append(set(known))
        turned_down.add("thin.example")
        return [], {"candidates": 1, "found": 0, "rejected": 1}

    monkeypatch.setattr("eventscout.discovery.find_sources", fake_find)
    for _ in range(2):
        discover_sources(db, FakeLLM(), None, [])
    assert "thin.example" not in seen[0] and "thin.example" in seen[1]
    db.set_kv("discovery_rejected", '{"thin.example": "2020-01-01"}')
    assert _recent_rejects(db) == {}  # worth another look after a while
