"""The periodic run: fetch -> dedupe/store -> locate -> filter -> score -> enrich -> report."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz

from eventscout.config import Config, default_config_path, load_config
from eventscout.db import Database
from eventscout.dates import now
from eventscout.filtering import hard_filter
from eventscout.geo import Geo
from eventscout.http import BlockedError, Fetcher, FetchError
from eventscout.images import find_image
from eventscout.llm import LLM, LLMError, LLMUnavailable, llm_model_name, make_llm, usage_delta
from eventscout.models import Event, RawEvent, Source
from eventscout.sources import ADAPTERS, Context
from eventscout.sources.jsonld import page_urls, parse_jsonld_events
from eventscout.tasks import html_to_text, read_details, reads, score_events, score_key

log = logging.getLogger("eventscout")


class RunLog:
    """Collects log lines for the run record while also emitting them to the process log."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, msg: str, level: int = logging.INFO) -> None:
        log.log(level, msg)
        with self._lock:
            self.lines.append(f"{datetime.now():%H:%M:%S} {msg}")

    def append(self, msg: str) -> None:  # list-like, for helpers that take a list
        self(msg)

    def text(self) -> str:
        return "\n".join(self.lines)


class PipelineSteps:
    """The fetch -> locate -> filter -> score -> enrich -> images steps, shared by the regular home run (Service)
    and one-time trip reports (trips.TripBuild). Subclasses provide cfg, db, tz, llm and trip_id; every step only
    sees events in its own scope (home events, or one trip's)."""

    cfg: Config
    db: Database
    tz: ZoneInfo
    trip_id: int | None = None
    llm: LLM

    # ------------------------------------------------------------------ fetch
    def _resolve_auto(self, src: Source, ctx: Context, rl: RunLog) -> Source:
        """Detect the concrete kind of an 'auto' source. The detected URL (e.g. a linked .ics feed) is kept in
        options._resolved_url so the configured URL stays the stable identity of the source."""
        if src.kind == "auto":
            from eventscout.detect import detect_kind

            det = detect_kind(src.url, ctx.fetcher, ctx)
            opts = {**src.options, "_resolved": True, "_resolved_url": det.url}
            self.db.update_source(src.id, kind=det.kind, options=opts)
            rl(f"{src.name}: detected as {det.kind} ({det.note or det.url})")
            src = src.model_copy(update={"kind": det.kind, "options": opts})
        if resolved := src.options.get("_resolved_url"):
            src = src.model_copy(update={"url": resolved})
        return src

    llm_error: str | None = None  # why the LLM couldn't be used in this run

    def _llm_down(self, rl: RunLog, reason: object) -> None:
        if self.llm_error is None:
            self.llm_error = str(reason)
            rl(f"the LLM can't be used: {reason}", logging.ERROR)

    def _fetch_one(self, src: Source, ctx: Context, rl: RunLog) -> tuple[Source, list, str | LLMUnavailable | None, str]:
        """(source, events in the window, error, note on how much of it the LLM had to read)"""
        reads.seen = reads.sent = 0
        src, events, err = self._fetch_source(src, ctx, rl)
        if isinstance(err, LLMUnavailable):
            return src, events, err, ""
        note = f" (LLM read {reads.sent} of {reads.seen} page sections)" if reads.seen else ""
        return src, events, err, note

    def _fetch_source(self, src: Source, ctx: Context, rl: RunLog) -> tuple[Source, list, str | LLMUnavailable | None]:
        try:
            src = self._resolve_auto(src, ctx, rl)
            adapter = ADAPTERS.get(src.kind)
            if adapter is None:
                return src, [], f"unknown source kind {src.kind!r}"
            events = [e for e in adapter.fetch(src, ctx) if ctx.in_window(e)]
            return src, events, None
        except BlockedError as exc:
            return src, [], f"blocked: {exc}"
        except LLMUnavailable as exc:
            return src, [], exc
        except (FetchError, LLMError, ValueError, KeyError) as exc:
            return src, [], f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001 - one bad source must not sink the run
            log.exception("source %s crashed", src.name)
            return src, [], f"{type(exc).__name__}: {exc}"

    def _fetch_all(self, ctx: Context, rl: RunLog, sources: list[Source] | None = None,
                   record=None) -> dict:
        """Fetch `sources` (default: the active/trial sources in the database) and store their events in this
        pipeline's scope. `record(source, count, error)` receives each result (default: saved on the source row)."""
        if sources is None:
            sources = self.db.list_sources(statuses=("active", "trial"))
        custom, unread = record, {}

        def record(src: Source, count: int, err: str | None, at_fault: bool = True) -> None:
            if custom:
                custom(src, count, err)
            else:
                self.db.record_source_result(src.id, count, err, at_fault=at_fault)

        rl(f"fetching {len(sources)} sources")
        total, new_ids = 0, set()
        failures = 0
        with ThreadPoolExecutor(max_workers=self.cfg.fetch.concurrency) as pool:
            futures = [pool.submit(self._fetch_one, s, ctx, rl) for s in sources]
            for fut in as_completed(futures):
                src, events, err, note = fut.result()
                if isinstance(err, LLMUnavailable):  # every source would say the same: one line for all of them
                    unread.setdefault(str(err), []).append(src.name)
                    failures += 1
                    record(src, 0, str(err), at_fault=False)
                    continue
                if err:
                    failures += 1
                    rl(f"  ✗ {src.name}: {err}", logging.WARNING)
                    record(src, 0, err)
                    continue
                for ev in events:
                    new_ids.add(self.db.upsert_event(ev, src, trip_id=self.trip_id))
                total += len(events)
                record(src, len(events), None)
                rl(f"  ✓ {src.name}: {len(events)} events{note}")
        for reason, names in unread.items():
            self._llm_down(rl, reason)
            rl(f"  ✗ {len(names)} source{'s' if len(names) != 1 else ''} not read, kept as they were: {', '.join(sorted(names))}",
               logging.WARNING)
        return {"sources": len(sources), "failed": failures, "events_seen": total, "unique_events": len(new_ids)}

    # ----------------------------------------------------------------- locate
    def _upcoming(self, ctx: Context, where: str = "", params: tuple = ()) -> list[Event]:
        return self.db.upcoming_events(ctx.window_start, ctx.window_end, where, params, trip_id=self.trip_id)

    def _locate(self, ctx: Context, rl: RunLog) -> dict:
        geo = Geo(self.cfg, self.db)
        todo = self._upcoming(ctx, "distance_miles IS NULL AND NOT geo_attempted AND NOT online")
        located = 0
        for n, ev in enumerate(todo, 1):
            fields = geo.locate(ev)
            self.db.update_event(ev.id, **fields)
            located += "distance_miles" in fields
            if n % 50 == 0 and n < len(todo):
                rl(f"  locating venues: {n}/{len(todo)}")
        if todo:
            rl(f"located {located}/{len(todo)} events ({geo.lookups} geocoder lookups)")
        return {"attempted": len(todo), "located": located, "geocoder_lookups": geo.lookups}

    # ----------------------------------------------------------------- filter
    def _filter(self, ctx: Context, rl: RunLog) -> dict:
        counts = {"ok": 0, "filtered": 0}
        for ev in self._upcoming(ctx):
            reason = hard_filter(ev, self.cfg)
            new_status = "filtered" if reason else "ok"
            counts[new_status] += 1
            if new_status != ev.status or reason != ev.filter_reason:
                self.db.update_event(ev.id, status=new_status, filter_reason=reason)
        rl(f"filters: {counts['ok']} kept, {counts['filtered']} excluded by hard rules")
        return counts

    # ------------------------------------------------------------------ score
    def _score(self, ctx: Context, rl: RunLog) -> dict:
        profile = self.cfg.profile
        # New feedback steers scoring of new listings; `eventscout rescore` re-ranks everything with it.
        fp, legacy_fp = profile.fingerprint(), profile.legacy_fingerprint()
        feedback = self.db.feedback_examples()
        events = self._upcoming(ctx, "status = 'ok'")
        need: list[tuple[Event, str]] = []
        cached = 0
        for ev in events:
            key = score_key(ev, fp)
            if ev.score_key == key and ev.score is not None:
                continue
            if ev.score is not None and ev.score_key == score_key(ev, legacy_fp):
                # Scored under the old fingerprint with the same profile: carry the score over to the new key.
                self.db.update_event(ev.id, score_key=key)
                if not self.db.get_cached_score(key):
                    self.db.put_cached_score(key, ev.score, ev.score_reason or "", ev.tags, ev.score_detail)
                cached += 1
                continue
            hit = self.db.get_cached_score(key)
            if hit is None and (hit := self.db.get_cached_score(score_key(ev, legacy_fp))):
                self.db.put_cached_score(key, *hit)
            if hit:
                score, reason, tags, detail = hit
                self.db.update_event(ev.id, score=score, score_reason=reason, tags=tags, score_detail=detail,
                                     score_key=key)
                cached += 1
            else:
                need.append((ev, key))
        if not need:
            rl(f"scoring: nothing new ({cached} reused from cache)")
            return {"scored": 0, "cached": cached}

        # Dedupe identical listings (e.g. weekly recurring shows) so each is scored once.
        unique: dict[str, list[Event]] = {}
        for ev, key in need:
            unique.setdefault(key, []).append(ev)
        reps = sorted(((evs[0], key) for key, evs in unique.items()), key=lambda r: r[0].start)
        cap = self.cfg.llm.max_scored_per_run
        deferred = max(0, len(reps) - cap)
        reps = reps[:cap]
        rl(f"scoring {len(reps)} unique listings ({len(need)} events, {cached} from cache) with {self.llm.name}"
           + (f"; {deferred} later listings deferred to the next run (llm.max_scored_per_run)" if deferred else ""))

        batch = self.cfg.llm.score_batch_size
        scored = errors = 0
        for i in range(0, len(reps), batch):
            chunk = reps[i : i + batch]
            try:
                results = score_events(self.llm, profile, [e for e, _ in chunk], feedback)
            except LLMUnavailable as exc:
                errors += 1
                self._llm_down(rl, exc)
                rl(f"scoring stopped: {len(reps) - i} listings wait for the next run", logging.WARNING)
                break
            except LLMError as exc:
                errors += 1
                rl(f"scoring batch failed: {exc}", logging.WARNING)
                if errors >= 3:
                    rl("too many scoring failures; stopping scoring for this run", logging.WARNING)
                    break
                continue
            done_now = min(i + batch, len(reps))
            if done_now < len(reps) and (i // batch) % 3 == 2:  # a progress line every few batches
                rl(f"  scored {done_now}/{len(reps)} listings")
            for rep, key in chunk:
                if rep.id not in results:
                    continue
                s = results[rep.id]
                self.db.put_cached_score(key, s.score, s.reason, s.tags, s.detail)
                for ev in unique[key]:
                    self.db.update_event(ev.id, score=s.score, score_reason=s.reason, tags=s.tags,
                                         score_detail=s.detail, score_key=key)
                    scored += 1
        return {"scored": scored, "cached": cached, "deferred": deferred,
                "llm_batches": (len(reps) + batch - 1) // batch, "errors": errors}

    # ----------------------------------------------------------------- enrich
    def _enrich(self, ctx: Context, rl: RunLog) -> dict:
        """Visit detail pages of top events missing a start time or price to fill the gaps."""
        limit = self.cfg.report.enrich_per_run
        if limit <= 0:
            return {"enriched": 0}
        cands = self._upcoming(
            ctx,
            "status='ok' AND NOT enriched AND score >= %s AND url IS NOT NULL AND (NOT time_known OR (price_min IS NULL AND is_free IS NULL))",
            (self.cfg.profile.min_score,),
        )
        cands.sort(key=lambda e: -(e.score or 0))
        cands = cands[:limit]
        by_url: dict[str, list[Event]] = {}
        for ev in cands:  # several dates of one show often share a page; fetch and read it once
            by_url.setdefault(ev.url, []).append(ev)
        # An event without a page of its own links to the listing it was found on. That page has been read already.
        listings = {u.rstrip("/") for src in self.db.list_sources() for u in page_urls(src)}
        listings |= {src.url.rstrip("/") for src in self._extra_listings()}
        done = pages_read = waiting = 0
        for url, evs in by_url.items():
            updates: dict[int, dict] = {ev.id: {"enriched": True} for ev in evs}
            try:
                if url.rstrip("/") not in listings:
                    res = ctx.fetcher.get(url)
                    img = find_image(res.text, res.url) if res.is_html else None
                    found = parse_jsonld_events(res.text, res.url, ctx.tz)
                    details: dict[int, RawEvent] = {}
                    if not found and res.is_html:
                        if self.llm_error:
                            raise LLMUnavailable(self.llm_error)
                        details = read_details(self.llm, self.cfg, evs, html_to_text(res.text, res.url), res.url,
                                               now(self.tz), db=self.db)
                        pages_read += 1
                    for ev in evs:
                        fields = updates[ev.id]
                        if ev.image_url is None and img:
                            fields["image_url"] = img
                        fields["image_checked"] = True
                        best = details.get(ev.id) or max(
                            found, key=lambda f: fuzz.token_set_ratio(f.title.lower(), ev.title.lower()), default=None)
                        if self._fill_gaps(ev, best, fields):
                            done += 1
            except LLMUnavailable as exc:  # not the page's fault: leave these events for the next run
                self._llm_down(rl, exc)
                waiting += len(evs)
                continue
            except (FetchError, LLMError) as exc:
                log.info("enrich %s failed: %s", url, exc)
            except Exception as exc:  # noqa: BLE001 - a malformed third-party page must not sink the run
                log.warning("enrich %s failed unexpectedly: %s: %s", url, type(exc).__name__, exc)
            for ev in evs:
                self.db.update_event(ev.id, **updates[ev.id])
        if cands:
            rl(f"enriched {done}/{len(cands)} top events from detail pages ({pages_read} pages read by the LLM)"
               + (f"; {waiting} wait for the next run" if waiting else ""))
        return {"enriched": done}

    def _extra_listings(self) -> list[Source]:
        """Listing pages this pipeline reads that aren't in the sources table (see TripBuild)."""
        return []

    @staticmethod
    def _fill_gaps(ev: Event, best: RawEvent | None, fields: dict) -> bool:
        """Add what `best` (the event as its own page has it) knows and `ev` lacks. False if it's a different event."""
        if best is None or best.start.date() != ev.start.date():
            return False
        if fuzz.token_set_ratio(best.title.lower(), ev.title.lower()) < 70:
            return False
        if not ev.time_known and best.time_known:
            fields.update(start=best.start, time_known=True, all_day=False)
        if best.end and not ev.end:
            fields["end"] = best.end
        for f in ("price_min", "price_max", "is_free", "cost_text", "address", "venue_name"):
            if getattr(ev, f) is None and getattr(best, f) is not None:
                fields[f] = getattr(best, f)
        if len(best.description) > len(ev.description):
            fields["description"] = best.description
        return True

    # ----------------------------------------------------------------- images
    def _images(self, ctx: Context, rl: RunLog) -> dict:
        """Give picks a thumbnail: the preview image (og:image etc.) of the event's own page. Linked, not copied."""
        limit = self.cfg.report.images_per_run
        if limit <= 0:
            return {"found": 0}
        cands = self._upcoming(
            ctx,
            "status='ok' AND image_url IS NULL AND NOT image_checked AND url IS NOT NULL AND (score >= %s OR starred)",
            (self.cfg.profile.min_score,),
        )
        cands.sort(key=lambda e: -(e.score or 0))
        cands = cands[:limit]
        by_url: dict[str, list[Event]] = {}
        for ev in cands:  # several events can share a listing page; fetch each page once
            by_url.setdefault(ev.url, []).append(ev)

        def look(url: str) -> str | None:
            try:
                res = ctx.fetcher.get(url)
                return find_image(res.text, res.url) if res.is_html else None
            except FetchError as exc:
                log.info("image lookup %s failed: %s", url, exc)
                return None
            except Exception as exc:  # noqa: BLE001 - same: skip this page, keep the run going
                log.warning("image lookup %s failed unexpectedly: %s: %s", url, type(exc).__name__, exc)
                return None

        found = 0
        with ThreadPoolExecutor(max_workers=self.cfg.fetch.concurrency) as pool:
            for url, img in zip(by_url, pool.map(look, by_url)):
                for ev in by_url[url]:
                    self.db.update_event(ev.id, image_checked=True, **({"image_url": img} if img else {}))
                    found += bool(img)
        dropped = self.db.drop_generic_images()
        if cands:
            rl(f"images: found {found}/{len(cands)} from event pages"
               + (f"; dropped {dropped} generic site images" if dropped else ""))
        return {"checked": len(cands), "found": found, "generic_dropped": dropped}


class Service(PipelineSteps):
    """Long-lived application state shared by the scheduler, CLI and web app."""

    def __init__(self, cfg: Config, config_path: str | Path | None = None):
        from eventscout.configfile import ConfigFile

        self.cfg = cfg
        self.config_file = ConfigFile(config_path or default_config_path(), Path(cfg.data_dir) / "config-backups")
        self.on_reload: list = []  # callbacks run after the config is reloaded (e.g. rescheduling cron jobs)
        self.tz = ZoneInfo(cfg.home.timezone)
        from eventscout.report import env

        env.globals["home_tz"] = self.tz
        self.db = Database(cfg.database, cfg.home.timezone)
        self.db.mark_stale_runs()
        self.run_lock = threading.Lock()
        self.trip_lock = threading.Lock()  # trip builds run one at a time, independently of the home run
        self._llm: LLM | None = None
        self.sync_seed_sources()

    @property
    def llm(self) -> LLM:
        if self._llm is None:
            self._llm = make_llm(self.cfg)
        return self._llm

    # Settings that the running process can't swap out; changing them takes effect on restart.
    _RESTART_ONLY = ("database", "web", "data_dir")

    def reload_config(self) -> list[str]:
        """Re-read config.yaml and apply it to the running service. Returns settings that need a restart."""
        new = load_config(self.config_file.path)
        restart = [k for k in self._RESTART_ONLY if getattr(new, k) != getattr(self.cfg, k)]
        if new.home.timezone != self.cfg.home.timezone:
            restart.append("home.timezone")
        for name in Config.model_fields:
            if name not in self._RESTART_ONLY:
                setattr(self.cfg, name, getattr(new, name))  # same Config object, so every holder sees the change
        self._llm = None  # provider/model settings may have changed
        self.sync_seed_sources()
        for callback in self.on_reload:
            callback()
        return restart

    def add_source_to_config(self, source_id: int, name: str, url: str, kind: str, options: dict | None = None) -> str | None:
        """Write a newly added source into config.yaml so the file stays the record of your sources.
        Returns a warning if the file couldn't be updated (the source still works from the database)."""
        from eventscout.configfile import ConfigFileError

        try:
            self.config_file.add_source(name, url, kind, {k: v for k, v in (options or {}).items() if not k.startswith("_")})
        except ConfigFileError as exc:
            return f"added, but not saved to config.yaml: {exc}"
        self.db.update_source(source_id, origin="seed")  # now managed by the config file like the other seeds
        self.reload_config()
        return None

    def sync_seed_sources(self) -> None:
        # 'auto' seeds are resolved to a concrete kind on their first run (see _resolve_auto).
        for s in self.cfg.sources:
            self.db.upsert_seed_source(s.name, s.url, s.kind, s.options, s.enabled)
        for name in self.db.disable_removed_seeds({s.url for s in self.cfg.sources}):
            log.info("seed source %s is no longer in the config; disabled", name)

    def context(self, fetcher: Fetcher, days: int | None = None) -> Context:
        start = now(self.tz)
        return Context(
            cfg=self.cfg, fetcher=fetcher, llm_factory=lambda: self.llm,
            window_start=start, window_end=start + timedelta(days=days or self.cfg.search.horizon_days),
            db=self.db,
        )

    def close(self) -> None:
        self.db.close()

    @property
    def is_running(self) -> bool:
        return self.run_lock.locked()

    # ------------------------------------------------------------------
    def run(self, *, discover: bool = False, send_email: bool = True) -> dict:
        if not self.run_lock.acquire(blocking=False):
            raise RuntimeError("a run is already in progress")
        try:
            return self._run(discover=discover, send_email=send_email)
        finally:
            self.run_lock.release()

    def _run(self, *, discover: bool, send_email: bool) -> dict:
        from eventscout.report import build_outputs  # avoid import cycle

        cfg, db = self.cfg, self.db
        rl = RunLog()
        run_id = db.start_run("discover+run" if discover else "run")
        stats: dict = {}
        status = "ok"
        self.llm_error = None
        t0 = time.monotonic()
        fetcher = Fetcher(cfg.fetch)
        llm_usage_before = None
        try:
            ctx = self.context(fetcher)
            if self._llm is not None:
                llm_usage_before = self._llm.usage.as_dict()

            if discover and cfg.discovery.enabled:
                from eventscout.discovery import discover_sources

                try:
                    stats["discovery"] = discover_sources(db, self.llm, ctx, rl)
                    db.set_kv("last_discovery", now(self.tz).isoformat())
                except (LLMError, FetchError) as exc:
                    if isinstance(exc, LLMUnavailable):
                        self._llm_down(rl, exc)
                    rl(f"discovery failed: {exc}", logging.WARNING)

            stats["fetch"] = self._fetch_all(ctx, rl)
            stats["locate"] = self._locate(ctx, rl)
            stats["filter"] = self._filter(ctx, rl)
            stats["score"] = self._score(ctx, rl)
            stats["enrich"] = self._enrich(ctx, rl)
            stats["images"] = self._images(ctx, rl)
            stats["sources"] = self._update_source_lifecycle(ctx, rl)
            db.prune_extractions()
            pruned = db.prune_events(now(self.tz) - timedelta(days=30))
            if pruned:
                rl(f"pruned {pruned} old events")
            stats["report"] = build_outputs(self, rl, send_email=send_email)
            if self.llm_error:
                status, stats["llm_error"] = "partial", self.llm_error
        except Exception as exc:  # record the failure, then re-raise for the caller/scheduler
            status = "error"
            rl(f"run failed: {type(exc).__name__}: {exc}", logging.ERROR)
            raise
        finally:
            fetcher.close()
            if self._llm is not None:
                usage = usage_delta(self._llm.usage.as_dict(), llm_usage_before)
                stats["llm"] = {"provider": self._llm.name, "model": llm_model_name(cfg), **usage}
            stats["seconds"] = round(time.monotonic() - t0, 1)
            db.finish_run(run_id, status, stats, rl.text())
        rl(f"run complete in {stats['seconds']}s")
        return stats

    # -------------------------------------------------------------- lifecycle
    def _update_source_lifecycle(self, ctx: Context, rl: RunLog) -> dict:
        min_score = self.cfg.profile.min_score
        relevant: dict[int, int] = {}
        for ev in self._upcoming(ctx, "status='ok' AND score >= %s", (min_score,)):
            for sid in ev.source_ids:
                relevant[sid] = relevant.get(sid, 0) + 1
        changes = {"promoted": 0, "retired": 0, "disabled": 0}
        for src in self.db.list_sources(statuses=("active", "trial")):
            count = relevant.get(src.id, 0)
            self.db.update_source(src.id, relevant_events=count)
            if src.status == "trial":
                if count > 0:
                    self.db.update_source(src.id, status="active")
                    changes["promoted"] += 1
                    rl(f"source promoted to active: {src.name} ({count} relevant events)")
                elif src.runs >= self.cfg.discovery.trial_runs and not self.llm_error:  # else: never really judged
                    self.db.update_source(src.id, status="retired")
                    changes["retired"] += 1
                    rl(f"source retired after trial with no relevant events: {src.name}")
            if src.consecutive_failures >= 5:
                self.db.update_source(src.id, status="disabled")
                changes["disabled"] += 1
                rl(f"source disabled after 5 consecutive failures: {src.name} ({src.last_error})", logging.WARNING)
        return changes
