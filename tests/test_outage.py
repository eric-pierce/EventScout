"""When the LLM can't be used, nothing is counted against sources or events, and the run says so."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from eventscout.config import ClaudeConfig, Home
from eventscout.llm import LLMUnavailable
from eventscout.llm.base import LLM, LLMError
from eventscout.llm.claude import ClaudeLLM, key_hint
from eventscout.models import RawEvent
from eventscout.pipeline import Service
from eventscout.trips import build_trip
from eventscout.web.app import create_app

from conftest import FakeLLM, at
from test_trips import make_trip, trip_sources  # noqa: F401 - fixture


class DownLLM(LLM):
    name = "down"

    def __init__(self):
        super().__init__()
        self.calls = []

    def json(self, *, system, user, schema, task):
        self.calls.append(task)
        raise LLMUnavailable("Anthropic rejected the API key (401 invalid key).")


@pytest.fixture
def api_error(monkeypatch):
    answer = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"type": "error", "error": {"type": "x", "message": answer["message"]}, "request_id": "req_1"}).encode()
            self.send_response(answer["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("x-should-retry", "false")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-SECRETPART")
    yield answer
    server.shutdown()


@pytest.mark.parametrize("status,message,down", [
    (401, "invalid x-api-key", True), (402, "billing", True), (403, "no access", True), (404, "model: nope", True),
    (429, "rate limit", True), (500, "oops", True), (529, "overloaded", True),
    (400, "Your credit balance is too low", True), (400, "prompt is too long", False),
])
def test_which_api_errors_mean_the_llm_is_down(api_error, status, message, down):
    api_error.update(status=status, message=message)
    with pytest.raises(LLMError) as exc:
        ClaudeLLM(ClaudeConfig(), Home()).json(system="s", user="u", schema={"type": "object"}, task="extract")
    assert isinstance(exc.value, LLMUnavailable) == down
    assert "SECRETPART" not in str(exc.value) and "req_1" not in str(exc.value)  # one message for all sources


def test_key_hints_name_the_problem_but_never_the_key():
    for key, hint in (('"sk-ant-api03-ABC"', "quotes"), ("sk-ant-api03-A\nBC", "line break"), ("sk-ant-oat01-ABC", "login token"),
                      ("sk-ant-admin01-ABC", "admin key"), ("ANTHROPIC_API_KEY=sk-ant-ABC", "starts with"),
                      ("hello-ABC", "doesn't look like"), ("sk-ant-api03-ABC", "disabled, deleted"), ("", "doesn't look like")):
        assert hint in key_hint(key) and "ABC" not in key_hint(key)


def _service(cfg, fake_adapter, monkeypatch, events):
    """A trial source the LLM reads: the adapter calls the LLM, as a web page would."""
    cfg.discovery.trial_runs = 3
    fake_adapter.events = events
    svc = Service(cfg)
    src = svc.db.list_sources()[0]
    svc.db.update_source(src.id, status="trial")
    real = type(fake_adapter).fetch

    def fetch(self, source, ctx):
        ctx.llm.json(system="", user="", schema={}, task="extract")
        return real(self, source, ctx)

    monkeypatch.setattr(type(fake_adapter), "fetch", fetch)
    return svc, src.id


def test_sources_are_not_blamed_for_an_outage(cfg, fake_adapter, monkeypatch):
    svc, sid = _service(cfg, fake_adapter, monkeypatch, [RawEvent(title="Jazz Night", start=at(1, 21))])
    svc._llm = DownLLM()
    for _ in range(7):  # more than trial_runs (retire) and 5 failures (disable)
        svc.run()
    src = next(s for s in svc.db.list_sources() if s.id == sid)
    assert (src.status, src.runs, src.consecutive_failures) == ("trial", 0, 0) and "rejected the API key" in src.last_error

    run = svc.db.recent_runs(1)[0]
    assert run["status"] == "partial" and run["log"].count("rejected the API key") == 1
    html = TestClient(create_app(svc)).get("/runs").text
    assert "The last run was incomplete" in html and "rejected the API key" in html

    svc._llm = FakeLLM()  # fixed: everything picks up where it was, and the banner goes
    svc.run()
    src = next(s for s in svc.db.list_sources() if s.id == sid)
    assert src.status == "active" and src.last_error is None
    assert svc.db.recent_runs(1)[0]["status"] == "ok"
    assert "The last run was incomplete" not in TestClient(create_app(svc)).get("/").text


def test_trial_sources_are_not_retired_while_events_cannot_be_scored(cfg, fake_adapter):
    """The source itself works, but nothing it finds can be judged relevant or not."""
    cfg.discovery.trial_runs = 2
    fake_adapter.events = [RawEvent(title="Jazz Night", start=at(1, 21))]
    svc = Service(cfg)
    sid = svc.db.list_sources()[0].id
    svc.db.update_source(sid, status="trial")
    svc._llm = DownLLM()
    for _ in range(3):
        svc.run()
    assert svc.db.list_sources()[0].status == "trial"
    assert svc._llm.calls.count("score") == 3  # one try per run, not three


def test_enrichment_waits_for_the_llm(cfg, fake_adapter, monkeypatch):
    cfg.report.enrich_per_run, cfg.report.images_per_run = 5, 0
    fake_adapter.events = [RawEvent(title="Jazz Night", start=at(1, 21), url="https://venue.example/jazz")]
    svc = Service(cfg)
    svc._llm = FakeLLM()

    class Page:
        url, text, is_html = "https://venue.example/jazz", "<p>Jazz Night $20</p>", True

    monkeypatch.setattr("eventscout.http.Fetcher.get", lambda self, url, **kw: Page)

    class ScoresOnly(FakeLLM):
        def json(self, *, task, **kw):
            if task == "enrich":
                raise LLMUnavailable("down")
            return super().json(task=task, **kw)

    svc._llm = ScoresOnly()
    svc.run()
    ev = svc.db.upcoming_events(at(-1), at(5))[0]
    assert ev.price_min is None and "1 wait for the next run" in svc.db.recent_runs(1)[0]["log"]
    svc._llm = FakeLLM()
    svc._llm.details = [{"id": 0, "start": at(1, 21).strftime("%Y-%m-%dT21:00"), "price_min": 20}]
    svc.run()
    assert svc.db.upcoming_events(at(-1), at(5))[0].price_min == 20


def test_a_trip_built_without_the_llm_fails_clearly(cfg, trip_sources):  # noqa: F811
    svc = Service(cfg)
    svc._llm = DownLLM()
    trip = make_trip(svc)
    build_trip(svc, trip.id)
    trip = svc.db.get_trip(trip.id)
    assert trip.status == "error" and "rejected the API key" in trip.log.splitlines()[-1]
