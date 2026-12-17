"""Fetching sources and the facts kept by hand, moved here from the old pipeline's main.py and
collect.py when that pipeline was deleted (2026-12-17). The source adapters, the scoring method
and the config files stay in pipeline/, which monitor uses as a library."""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import yaml
from pydantic import ValidationError

from pipeline.adapters import gdelt_doc, gdelt_gkg, html_scrape, json_api, reliefweb, rss
from pipeline.adapters.base import FetchError, FetchResult
from pipeline.models import (
    AnchorReading,
    Diff,
    Gtd,
    Item,
    SisAnnual,
    SourceHealth,
    Tesat,
    TesatYear,
    ValueChange,
)
from pipeline.process.normalize import normalize
from pipeline.store import state

ROOT = Path(__file__).parents[1]
CONFIG = ROOT / "pipeline" / "config"
GTD = ROOT / "static" / "gtd_aggregates.json"

# Hourly sources keep the last 48 h of items in the buffer.
KEEP = timedelta(hours=48)
GDELT_WINDOW = timedelta(hours=3)
# GitHub runs scheduled workflows late or skips them (4 of about 15 collector runs fired on the
# night of 2026-10-22), so GDELT is asked from the oldest query's last success, up to a day.
GDELT_MAX_WINDOW = timedelta(hours=24)
COLLECTED_FRESH = timedelta(hours=6)
# GDELT queries catch up from their own last success, up to 24 hours back, so a query loses
# nothing until it has failed for a day: that is its limit.
GDELT_FRESH = timedelta(hours=24)

log = logging.getLogger("monitor.fetching")


def load_config() -> tuple[list[dict], list[dict]]:
    """All sources from sources.yaml and the GDELT DOC queries from keywords.yaml."""
    sources = yaml.safe_load((CONFIG / "sources.yaml").read_text())["sources"]
    queries = yaml.safe_load((CONFIG / "keywords.yaml").read_text())["gdelt_doc"]["queries"]
    return sources, queries


def fetch_all(sources: list[dict], queries: list[dict], since: datetime,
              now: datetime) -> dict[str, FetchResult]:
    """Non-GDELT adapters run in parallel; GDELT runs on its own thread, one call at a time."""
    def run_one(src: dict) -> FetchResult:
        if src["adapter"] == "gdelt_doc":
            # A source may carry its own queries (e.g. outlets only reachable through GDELT).
            return gdelt_doc.fetch(src, src.get("queries") or queries, since, now)
        if src["adapter"] == "rss":
            return rss.fetch(src)
        if src["adapter"] == "html_scrape":
            return html_scrape.fetch(src)
        if src["adapter"] == "json_api":
            return json_api.fetch(src)
        if src["adapter"] == "reliefweb":
            return reliefweb.fetch(src, since)
        raise ValueError(f"unknown adapter {src['adapter']!r} for {src['id']}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {s["id"]: pool.submit(run_one, s) for s in sources}
        results = {}
        for sid, fut in futures.items():
            try:
                results[sid] = fut.result()
            except Exception as e:  # an adapter bug fails its source, never the run
                log.exception("adapter crashed for %s", sid)
                results[sid] = FetchResult(source_id=sid, ok=False,
                                           error=f"adapter crashed: {type(e).__name__}: {e}")
    return results


def normalize_all(sources: list[dict], results: dict[str, FetchResult], now: datetime,
                  seen: dict[str, str]) -> list[Item]:
    """Normalize every fetched item. An item that fails validation is dropped and noted in
    its source's error text, so it shows on the sources page."""
    items: list[Item] = []
    for src in sources:
        res = results[src["id"]]
        bad = []
        for raw in res.items:
            try:
                items.append(normalize(raw, src, now, seen))
            except ValidationError as e:
                bad.append(f"{raw.url}: {e.errors()[0]['msg']}")
        if bad:
            log.warning("%s: %d items failed to normalize, first: %s", src["id"], len(bad), bad[0])
            res.error = "; ".join(filter(None, [res.error,
                                                f"{len(bad)} items failed to normalize: {bad[0]}"]))
        log.info("%-10s ok=%s items=%d %s", src["id"], res.ok, len(res.items), res.error or "")
    return items


def gdelt_since(health: dict, now: datetime) -> datetime:
    """Start of the GDELT window: the oldest last success of any GDELT query, so hours that
    were missed are filled in; at least GDELT_WINDOW and at most GDELT_MAX_WINDOW back."""
    times = [datetime.fromisoformat(t) for h in health.values() for t in
             (h.get("parts") or {}).values()]
    oldest = min(times, default=now - GDELT_WINDOW)
    return max(now - GDELT_MAX_WINDOW, min(oldest, now - GDELT_WINDOW))


def update_health(health: dict, results: dict, now: datetime) -> dict:
    """Each collected source's last success and error, from this run's results."""
    out = dict(health)
    for sid, res in results.items():
        h = health.get(sid, {})
        last = now.isoformat() if res.ok else h.get("last_success")
        entry = {"last_error": h.get("last_error") if res.ok else now.isoformat(),
                 "error": None if res.ok else res.error, "items": len(res.items)}
        if res.parts:
            # GDELT rate-limits GitHub, so all queries rarely succeed in one run. The source
            # counts as succeeding once every query has succeeded at some point: its
            # last_success is the oldest of its queries' last successes.
            parts = {q: t for q, t in (h.get("parts") or {}).items() if q in res.parts}
            parts |= dict.fromkeys(res.parts_ok, now.isoformat())
            last = min(parts[q] for q in res.parts) if set(parts) >= set(res.parts) else None
            entry["parts"] = parts
        out[sid] = {"last_success": last, **entry}
    return out


def collected_health(sources: list[dict], buffered: list[Item], health: dict[str, dict],
                     since: datetime, now: datetime) -> dict[str, FetchResult]:
    """Health for sources fetched every hour: ok when a run succeeded within 6 hours (RSS)
    or, for GDELT queries, each query within 24 hours; the item count is the source's buffered
    items in this run's window."""
    out = {}
    for s in sources:
        h = health.get(s["id"], {})
        fresh = GDELT_FRESH if s.get("adapter") == "gdelt_doc" else COLLECTED_FRESH
        last = datetime.fromisoformat(h["last_success"]) if h.get("last_success") else None
        ok = last is not None and now - last <= fresh
        count = sum(1 for i in buffered if i.source_id == s["id"] and i.published_at >= since)
        out[s["id"]] = FetchResult(source_id=s["id"], ok=ok, item_count=count,
                                   error=None if ok else (h.get("error") or
                                   f"no successful run in {fresh.total_seconds() / 3600:.0f} h"))
    return out


def run_gkg(src: dict, baselines: dict, now: datetime) -> FetchResult:
    """Read new GKG files into baselines (in place). Missing files make the source failed only
    when nothing could be read at all."""
    try:
        records, missing, error = gdelt_gkg.fetch(src, set(baselines["gkg"]["processed"]))
    except FetchError as e:
        return FetchResult(source_id=src["id"], ok=False, error=str(e))
    state.merge_gkg(baselines, records, now)
    log.info("gdelt_gkg  files=%d missing=%d", len(records), len(missing))
    return FetchResult(source_id=src["id"], ok=bool(records) or not missing,
                       error=error, http_status=200)


def diff(prev_run: dict | None, anchors: list[AnchorReading],
         health: list[SourceHealth]) -> Diff:
    """Official level and source status changes since the previous run."""
    if not prev_run:
        return Diff()
    prev_anchors = {a["id"]: a for a in prev_run.get("anchors", [])}
    prev_sources = {s["id"]: s["status"] for s in prev_run.get("sources", [])}
    anchor_changes = []
    for a in anchors:
        old = prev_anchors.get(a.id)
        if old is None or a.raw is None:
            continue
        if old.get("raw") != a.raw:
            anchor_changes.append(ValueChange(id=a.id, value_from=old.get("raw"), value_to=a.raw))
        elif old.get("text_hash") and a.text_hash and old["text_hash"] != a.text_hash:
            # Same level, different wording: worth a look (the SIS paragraph especially).
            anchor_changes.append(ValueChange(id=a.id, value_from="text", value_to="text changed"))
    source_changes = [ValueChange(id=h.id, value_from=prev_sources[h.id], value_to=h.status)
                      for h in health if h.id in prev_sources and prev_sources[h.id] != h.status]
    return Diff(anchor_changes=anchor_changes, source_changes=source_changes)


def load_tesat() -> Tesat | None:
    """TE-SAT figures from manual_anchors.yaml, or None while they are not filled in."""
    t = yaml.safe_load((CONFIG / "manual_anchors.yaml").read_text()).get("tesat") or {}
    if t.get("attacks_total") is None:
        return None
    year = {k: t.get(k) for k in ("data_year", "attacks_total", "attacks_completed",
                                  "member_states_with_attacks", "fatalities", "arrests_total")}
    prev = t.get("previous_year")
    return Tesat(report_year=t["report_year"], url=t["url"], current=TesatYear(**year),
                 attacks_failed=t["attacks_failed"], attacks_foiled=t["attacks_foiled"],
                 attacks_by_ideology=t["attacks_by_ideology"],
                 arrests_by_ideology=t["arrests_by_ideology"],
                 slovakia_attacks=t["slovakia"]["attacks"],
                 slovakia_arrests=t["slovakia"]["arrests"],
                 previous=TesatYear(**prev) if prev else None)


def load_sis_annual() -> SisAnnual | None:
    """The SIS annual report summary from manual_anchors.yaml, or None while it is empty."""
    s = yaml.safe_load((CONFIG / "manual_anchors.yaml").read_text()).get("sis_annual") or {}
    if not s.get("report_year"):
        return None
    return SisAnnual(**s)


def load_gtd() -> Gtd | None:
    """GTD yearly counts from static/gtd_aggregates.json, or None until Adam has run
    pipeline.tools.gtd_aggregates on the GTD download."""
    return Gtd.model_validate_json(GTD.read_text()) if GTD.exists() else None
