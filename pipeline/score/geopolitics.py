"""Geopolitics tab: activity and tone against normal per theatre (never a threat level), and
the hand-entered watchlist. monitor.briefing writes the brief. There is no official scale to
anchor a geopolitical "threat" to, so the tab measures activity only."""

from datetime import date, datetime, timedelta
from statistics import median

import yaml

from ..models import Activity, Tone, WatchlistEntry
from .components import curve


def daily_activity(baselines: dict, spec: dict, day: str) -> int:
    day_counts = baselines.get("gkg", {}).get("daily", {}).get(day, {})
    return sum(day_counts.get(theme, {}).get(cc, 0)
               for theme in spec["themes"] for cc in spec["countries"])


def daily_tone(baselines: dict, spec: dict, day: str) -> float | None:
    """Average tone of the theatre's articles on a day, or None without tone data."""
    gkg = baselines.get("gkg", {})
    tone = gkg.get("tone", {}).get(day, {})
    total = sum(tone.get(t, {}).get(c, 0.0) for t in spec["themes"] for c in spec["countries"])
    n = sum(gkg.get("daily", {}).get(day, {}).get(t, {}).get(c, 0)
            for t in spec["themes"] for c in spec["countries"])
    return total / n if n and day in gkg.get("tone", {}) else None


def tone(baselines: dict, spec: dict, now: datetime, cfg: dict) -> Tone | None:
    """Tone on the latest complete day against the median of earlier complete days (90 days);
    None until 14 days with tone exist."""
    mc = cfg["media"]
    files = baselines.get("gkg", {}).get("files_per_day", {})
    today = now.strftime("%Y-%m-%d")
    days = sorted(d for d, n in files.items() if n >= mc["min_files_per_day"] and d < today)
    values = [(d, v) for d in days if (v := daily_tone(baselines, spec, d)) is not None]
    if len(values) < mc["min_history_days"] + 1:
        return None
    latest_day, latest = values[-1]
    start = (date.fromisoformat(latest_day) - timedelta(days=mc["baseline_days"])).isoformat()
    history = [v for d, v in values[:-1] if d >= start]
    return Tone(value=round(latest, 3), baseline_median=round(median(history), 3))


def activity(baselines: dict, spec: dict, now: datetime, cfg: dict) -> tuple[Activity, list]:
    """(activity on the latest complete day against its 90-day median, 30-day sparkline)."""
    mc = cfg["media"]
    files = baselines.get("gkg", {}).get("files_per_day", {})
    today = now.strftime("%Y-%m-%d")
    complete = sorted(d for d, n in files.items() if n >= mc["min_files_per_day"] and d < today)
    if not complete:
        return Activity(value=None), []
    counts = {d: daily_activity(baselines, spec, d) for d in complete}
    latest = complete[-1]
    start = (date.fromisoformat(latest) - timedelta(days=mc["baseline_days"])).isoformat()
    history = [counts[d] for d in complete[:-1] if d >= start]
    if len(history) < mc["min_history_days"]:
        return Activity(value=None, articles_24h=counts[latest]), []
    base = max(median(history), mc["theatre_floor"])
    spark = [round(curve(counts[d] / base, cfg), 3) for d in complete[-30:]]
    return Activity(value=round(curve(counts[latest] / base, cfg), 4),
                    articles_24h=counts[latest], baseline_median=float(median(history))), spark


def watchlist(path, now: datetime) -> list[WatchlistEntry]:
    """The hand-entered dates from watchlist.yaml (verified), future only. monitor.briefing
    adds the dates found in the news."""
    today = now.date()
    entries = []
    for e in (yaml.safe_load(path.read_text()) or {}).get("events") or []:
        d = e["date"] if isinstance(e["date"], date) else date.fromisoformat(str(e["date"]))
        if d >= today:
            entries.append(WatchlistEntry(date=d, title_en=e["title_en"],
                                          title_sk=e.get("title_sk"), origin="manual",
                                          verified=True, url=e.get("url")))
    return sorted(entries, key=lambda e: e.date)


def theatre_countries(config_dir) -> dict[str, list[str]]:
    """Theatre id -> its ISO countries, with EU expanded to the member states listed for GKG."""
    sources = yaml.safe_load((config_dir / "sources.yaml").read_text())["sources"]
    eu = next(s["gkg"]["eu"] for s in sources if s["adapter"] == "gdelt_gkg")
    theatres = yaml.safe_load((config_dir / "theatres.yaml").read_text())["theatres"]
    return {t["id"]: sorted({m for c in t["activity"]["countries"]
                             for m in (eu if c == "EU" else [c])}) for t in theatres}
