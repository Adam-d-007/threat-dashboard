import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from monitor import fetching
from monitor.fetching import CONFIG
from pipeline import anchors
from pipeline.adapters import (
    base,
    dates,
    gdelt_doc,
    gdelt_gkg,
    html_scrape,
    json_api,
    reliefweb,
    rss,
)
from pipeline.adapters.base import FetchError, FetchResult, RawItem
from pipeline.health import flagged, run_status, source_health
from pipeline.process.normalize import canonical_url, clean_text, normalize

NOW = datetime(2026, 10, 22, 11, 0, tzinfo=UTC)
FIXTURES = Path(__file__).parents[1] / "fixtures"
SRC = {"id": "x", "name": "X", "tier": "B", "group": "slovak_press"}


@pytest.mark.parametrize("raw, expected", [
    ("https://WWW.Teraz.sk/a/b/?utm_source=rss&utm_medium=feed", "https://www.teraz.sk/a/b"),
    ("https://example.sk/clanok/1/amp", "https://example.sk/clanok/1"),
    ("https://example.sk/amp/clanok/1", "https://example.sk/clanok/1"),
    ("https://example.sk/clanok.amp?id=3&amp=1#top", "https://example.sk/clanok?id=3"),
    ("https://example.sk/ampere/x", "https://example.sk/ampere/x"),
    # A bare key must stay bare: minv.sk routes on it.
    ("https://www.minv.sk/?tlacove-spravy&sprava=x&utm_source=rss",
     "https://www.minv.sk/?tlacove-spravy&sprava=x"),
    ("https://dennikn.sk/minuta/feed/?cat=430", "https://dennikn.sk/minuta/feed?cat=430"),
])
def test_canonical_url(raw, expected):
    assert canonical_url(raw) == expected


def test_clean_text_strips_html_and_truncates():
    assert clean_text("<p>A &amp; <b>B</b></p>") == "A & B"
    long = clean_text("word " * 100)
    assert len(long) == 300 and long.endswith("…")


def test_rss_parse_dates_and_missing_dates():
    tasr = rss.parse((FIXTURES / "tasr.xml").read_bytes())
    assert tasr[0].published_at == datetime(2026, 10, 22, 7, 24, tzinfo=UTC)
    europol = rss.parse((FIXTURES / "europol.xml").read_bytes())
    assert europol[0].published_at is None


def test_rss_rejects_html_page():
    with pytest.raises(FetchError):
        rss.parse(b"<!DOCTYPE html><html><head><title>Security Verification</title></head></html>")


def test_gdelt_parse():
    items = gdelt_doc.parse(json.loads((FIXTURES / "gdelt_doc.json").read_text()))
    assert [i.lang for i in items] == ["sk", "und"]
    assert items[0].published_at == datetime(2026, 10, 22, 7, 15, tzinfo=UTC)


def _response(status):
    return httpx.Response(status, request=httpx.Request("GET", "https://x"))


def test_get_does_not_retry_404(monkeypatch):
    calls = []
    monkeypatch.setattr(httpx, "get", lambda *a, **k: calls.append(1) or _response(404))
    with pytest.raises(FetchError) as e:
        base.get("https://x", backoff_s=0, check_robots=False)
    assert e.value.http_status == 404 and len(calls) == 1


def test_get_retries_503_then_succeeds(monkeypatch):
    statuses = iter([503, 429, 200])
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _response(next(statuses)))
    assert base.get("https://x", backoff_s=0, check_robots=False).status_code == 200


def test_health_failed_then_stale():
    ok = source_health(SRC, FetchResult("x", ok=True, items=[]), None, NOW)
    assert ok.status == "ok" and ok.last_success == NOW
    prev = ok.model_dump(mode="json")
    failed = source_health(SRC, FetchResult("x", ok=False, error="HTTP 404"), prev,
                           NOW + timedelta(hours=12))
    assert failed.status == "failed" and failed.last_success == NOW
    stale = source_health(SRC, FetchResult("x", ok=False, error="HTTP 404"), prev,
                          NOW + timedelta(hours=49))
    assert stale.status == "stale"
    # A first failure 12 h after a success is shown but not flagged; a day later it is.
    assert run_status([ok, failed], "ok", NOW) == "partial"  # one press source is not ten
    assert not flagged(failed, NOW + timedelta(hours=12))
    assert flagged(failed, NOW + timedelta(hours=25)) and flagged(stale, NOW)
    assert run_status([ok], "ok", NOW) == "partial"  # one press source is not ten


def test_run_status_needs_gdelt_and_ten_press_sources():
    def h(i, group="slovak_press", status="ok"):
        return source_health(SRC | {"id": i, "group": group},
                             FetchResult(i, ok=status == "ok", items=[]), None, NOW)
    press = [h(f"p{i}") for i in range(12)]
    gdelt = h("gdelt_doc", group="backbone")
    assert run_status([gdelt, *press], "ok", NOW) == "ok"
    assert run_status([gdelt, *press], "fallback", NOW) == "partial"  # the LLM must succeed
    assert run_status([h("gdelt_doc", "backbone", "failed"), *press], "ok", NOW) == "partial"
    assert run_status([gdelt, *press[:9]], "ok", NOW) == "partial"  # only 9 press sources
    # The Council's feed, slow once (2026-10-27) after a success the run before: not flagged.
    slow = source_health(SRC | {"id": "consilium", "group": "official"},
                         FetchResult("consilium", ok=False, error="ReadTimeout"),
                         h("consilium", "official").model_dump(mode="json"),
                         NOW + timedelta(hours=15))
    assert slow.status == "failed" and run_status(
        [gdelt, *press, slow], "ok", NOW + timedelta(hours=15)) == "ok"
    assert run_status([gdelt, *press, h("y", group="analysis", status="failed")],
                      "ok", NOW) == "partial"  # any failed source


def test_source_turns_stale_after_six_empty_runs_only_if_it_had_items():
    prev = None
    for n in range(6):
        res = FetchResult("x", ok=True, items=[RawItem(url="https://a/1", title="t", published_at=None)] if n == 0 else [])
        h = source_health(SRC, res, prev, NOW + timedelta(hours=12 * n))
        prev = h.model_dump(mode="json")
    assert h.status == "ok" and h.zero_runs == 5
    h = source_health(SRC, FetchResult("x", ok=True, items=[]), prev, NOW + timedelta(days=4))
    assert h.status == "stale" and h.error == "no items for 6 runs"
    sparse = source_health(SRC | {"sparse": True}, FetchResult("x", ok=True, items=[]), prev,
                           NOW + timedelta(days=4))
    assert sparse.status == "ok" and sparse.zero_runs == 6  # a few items a week is normal
    prev = None
    for _ in range(8):  # e.g. GDELT GKG: never items, so never stale for being empty
        h = source_health(SRC, FetchResult("x", ok=True, items=[]), prev, NOW)
        prev = h.model_dump(mode="json")
    assert h.status == "ok" and h.zero_runs == 8


def test_item_urls_are_found_in_stored_runs_but_not_the_index(tmp_path):
    from pipeline.store import state
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "index.json").write_text(json.dumps({"runs": ["2026-10-23T04"]}))
    (runs / "2026-10-23T04.json").write_text(json.dumps(
        {"items": [{"id": "a", "url": "https://dennikn.sk/minuta/1"}, {"id": "b", "url": "x"}]}))
    assert state.item_urls_from_runs(tmp_path, {"a"}) == {"a": "https://dennikn.sk/minuta/1"}


def _buffer(path):
    return json.loads((path / "rss_buffer.json").read_text())


def _buffered_item(**overrides):
    item = {
        "id": "buffered-1", "source_id": "tasr", "tier": "B",
        "url": "https://www.teraz.sk/slovensko/scrolled-off/1000009-clanok.html",
        "title": "Teroristická bunka rozbitá: item that scrolled off the feed", "lang": "sk",
        "published_at": "2026-10-22T02:00:00Z", "published_estimated": False,
        "fetched_at": "2026-10-22T02:35:00Z", "snippet": "", "domain": "teraz.sk",
        "also_reported_by": [], "gdelt": None,
    }
    return item | overrides


# --- robots.txt, dates, scraping adapters ---------------------------------------------

def _robots_mock(monkeypatch, status, body=""):
    base._robots.clear()

    def fake_get(url, **kw):
        assert url.endswith("/robots.txt")
        return httpx.Response(status, text=body, request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx, "get", fake_get)


def test_robots_rules(monkeypatch):
    _robots_mock(monkeypatch, 200, "User-agent: *\nDisallow: /feed/\n")
    assert not base.robots_allowed("https://a.example/feed/")
    assert base.robots_allowed("https://a.example/news/")
    _robots_mock(monkeypatch, 403)  # bot wall in front of robots.txt: RFC 9309 says allowed
    assert base.robots_allowed("https://b.example/x")
    _robots_mock(monkeypatch, 503)
    with pytest.raises(FetchError, match="unreachable"):
        base.robots_allowed("https://c.example/x")
    base._robots.clear()


def test_rss_reads_cest_as_utc_plus_2():
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
    <item><title>Advisory</title><link> https://cert.example/a </link>
    <pubDate>Tue, 21 Oct 2026 14:30:00 CEST</pubDate></item></channel></rss>"""
    item = rss.parse(feed)[0]
    assert item.published_at == datetime(2026, 10, 21, 12, 30, tzinfo=UTC)
    assert item.url == "https://cert.example/a"


def test_postfilter_excludes_ads_and_keeps_newest():
    items = rss.parse(b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
    <item><title>Real news</title><link>https://t.example/1</link><pubDate>Wed, 22 Oct 2026 08:00:00 +0000</pubDate></item>
    <item><title>Buy this (x)</title><link>https://t.example/2</link><pubDate>Wed, 22 Oct 2026 09:00:00 +0000</pubDate></item>
    <item><title>Older</title><link>https://t.example/3</link><pubDate>Mon, 20 Oct 2026 08:00:00 +0000</pubDate></item>
    </channel></rss>""")
    kept = base.postfilter(items, {"exclude_title": r"\(x\)\s*$", "max_items": 1})
    assert [i.title for i in kept] == ["Real news"]


def test_parse_local_dates():
    assert dates.parse_local_date("vyhlásený dňa 23. augusta 2017") == date(2017, 8, 23)
    assert dates.parse_local_date("do 30 listopada 2026 r.") == date(2026, 11, 30)
    assert dates.parse_local_date("Sinds 12 december 2023 is") == date(2023, 12, 12)
    with pytest.raises(ValueError):
        dates.parse_local_date("no date here")


SK_CERT_CFG = {"item": "article.news-short", "title": "h3.news-list-title a",
               "link": "h3.news-list-title a", "date": "time.news-list-time",
               "date_attr": "datetime", "date_format": "%Y-%d-%m", "tz": "Europe/Bratislava"}


def test_html_scrape_parses_and_dedupes():
    html = (FIXTURES / "html" / "sk_cert.html").read_text()
    items = html_scrape.parse(html, "https://www.sk-cert.sk/sk/aktuality/index.html", SK_CERT_CFG)
    assert len(items) == 2
    assert items[0].url == "https://www.sk-cert.sk/sk/varovanie-1/index.html"
    # 21 Oct 2026 00:00 in Bratislava (CEST) is 20 Oct 22:00 UTC; the day has no time.
    assert items[0].published_at == datetime(2026, 10, 20, 22, 0, tzinfo=UTC)
    assert items[0].date_only


def test_html_scrape_fails_loudly_on_a_bot_wall():
    with pytest.raises(FetchError, match="no items match"):
        html_scrape.parse("<html><title>Just a moment...</title></html>", "https://x", SK_CERT_CFG)


def test_json_api_parse():
    data = {"pages": [{"title": "NATO news", "link": "/en/news/1", "pageDate": "21 October 2026",
                       "description": "d", "googleAPIConfig": {"ignored": True}}]}
    cfg = {"items": "pages", "title": "title", "link": "link", "date": "pageDate",
           "snippet": "description", "date_format": "%d %B %Y", "base": "https://www.nato.int"}
    item = json_api.parse(data, cfg)[0]
    assert item.url == "https://www.nato.int/en/news/1" and item.date_only


def _raw_date_only(day_utc_midnight):
    return RawItem(url="https://x.sk/a", title="t", published_at=day_utc_midnight, date_only=True)


def test_date_only_item_uses_first_sighting_on_that_day():
    day = datetime(2026, 10, 22, 0, 0, tzinfo=UTC)
    src = {"id": "s", "tier": "A", "lang": "sk"}
    seen_10 = datetime(2026, 10, 22, 10, 35, tzinfo=UTC)
    item = normalize(_raw_date_only(day), src, seen_10, {})
    assert item.published_at == seen_10 and item.published_estimated
    # First seen days later: midday of its own date, not the late sighting.
    late = normalize(_raw_date_only(day), src, datetime(2026, 10, 25, 9, 0, tzinfo=UTC), {})
    assert late.published_at == datetime(2026, 10, 22, 12, 0, tzinfo=UTC)


# --- anchors ---------------------------------------------------------------------------

def _html(name):
    return (FIXTURES / "html" / f"{name}.html").read_text()


def test_sis_parser():
    r = anchors.parse_sis(_html("sis"))
    assert r["raw"] == "2" and r["since"] == date(2017, 8, 23) and len(r["text_hash"]) == 40


def test_sis_parser_fails_loudly_when_layout_changes():
    with pytest.raises(anchors.AnchorError):
        anchors.parse_sis("<div class='main-column'><p>Nový text bez úrovne.</p></div>")


def test_ocam_nctv_parsers():
    assert anchors.parse_ocam(_html("ocam"))["raw"] == "grave"
    n = anchors.parse_nctv(_html("nctv"))
    assert n["raw"] == "substantieel" and n["since"] == date(2023, 12, 12)
    two_visible = _html("ocam").replace('"faible" style="display: none;"', '"faible" style="display:block"')
    with pytest.raises(anchors.AnchorError, match="found 2"):
        anchors.parse_ocam(two_visible)


def test_mswia_national_level_detail_and_expiry():
    r = anchors.parse_mswia(_html("mswia"), today=date(2026, 10, 22))
    assert r["raw"] == "BRAVO" and r["stale_reason"] is None
    assert "CHARLIE" in r["detail"] and "BRAVO-CRP" in r["detail"] and "SECOND ALERT" not in r["detail"]
    assert "expired on 2026-11-30" in anchors.parse_mswia(_html("mswia"), today=date(2026, 12, 1))["stale_reason"]


def _fcdo(sentence, doc_type="travel_advice"):
    body = f'<h3 id="terrorism-in-x">Terrorism in X</h3><div role="note"><p>{sentence}</p></div>'
    return {"document_type": doc_type,
            "details": {"parts": [{"slug": "summary", "body": "<p>very likely</p>"},
                                  {"slug": "safety-and-security", "body": body}]}}


@pytest.mark.parametrize("sentence, raw", [
    ("Terrorists are very likely to try to carry out attacks in France.", "very likely"),
    ("Terrorists are likely to try to carry out attacks in the Netherlands.", "likely"),
    ("Terrorist attacks in Slovakia cannot be ruled out.", "cannot be ruled out"),
])
def test_fcdo_phrases(sentence, raw):
    assert anchors.parse_fcdo(_fcdo(sentence))["raw"] == raw


def test_fcdo_rejects_redirects_and_unknown_wording():
    with pytest.raises(anchors.AnchorError, match="redirect"):
        anchors.parse_fcdo(_fcdo("x", doc_type="redirect"))
    with pytest.raises(anchors.AnchorError, match="not recognised"):
        anchors.parse_fcdo(_fcdo("Terrorism risk is moderate."))


US_RSS = """<rss><channel>
<item><title>Slovakia - Level 1: Exercise Normal Precautions</title>
<link>https://travel.state.gov/x/destination.svk.html</link>
<category>Level 1: Exercise Normal Precautions</category><category>LO</category>
<category>advisory</category></item>
<item><title>France - Level 2: Exercise Increased Caution</title>
<category>Level 2: Exercise Increased Caution</category><category>FR</category></item>
</channel></rss>"""


def test_travel_advice_parsers_read_each_format():
    fips = {"LO": "SK", "FR": "FR"}
    assert anchors.parse_us_state(US_RSS, fips) == {
        "SK": {"raw": "Level 1", "detail": "Slovakia - Level 1: Exercise Normal Precautions",
               "url": "https://travel.state.gov/x/destination.svk.html"},
        "FR": {"raw": "Level 2", "detail": "France - Level 2: Exercise Increased Caution",
               "url": None}}
    ca = {"data": {"SK": {"advisory-state": 0,
                          "eng": {"advisory-text": "Exercise normal security precautions",
                                  "url-slug": "slovakia"}}}}
    assert anchors.parse_ca_gc(ca)["SK"] == {
        "raw": "normal precautions", "detail": "Exercise normal security precautions",
        "url": "https://travel.gc.ca/destinations/slovakia"}
    flags = dict.fromkeys(["warning", "partialWarning", "situationWarning",
                           "situationPartWarning"], False)
    de = {"response": {"lastModified": 1, "1": {"countryCode": "SK", **flags},
                       "2": {"countryCode": "UA", **flags, "warning": True},
                       "3": {"countryCode": "IL", **flags, "situationPartWarning": True}}}
    assert {k: v["raw"] for k, v in anchors.parse_de_aa(de).items()} == {
        "SK": "keine Warnung", "UA": "Reisewarnung", "IL": "Teilreisewarnung"}
    nz = ('{&quot;code&quot;:&quot;sk&quot;,&quot;link&quot;:{&quot;title&quot;:&quot;Slovakia'
          ' (Slovak Republic)&quot;,&quot;href&quot;:&quot;/destinations/slovakia&quot;},'
          '&quot;region&quot;:&quot;Europe&quot;,&quot;adviceLevel&quot;:&quot;low&quot;},'
          '{"code":"bg","link":{"title":"Bulgaria","href":"/destinations/bulgaria"},'
          '"region":"Europe","adviceLevel":"normal"}')
    assert anchors.parse_nz_safetravel(nz) == {
        "SK": {"raw": "Level 1", "detail": None,
               "url": "https://www.safetravel.govt.nz/destinations/slovakia"},
        "BG": {"raw": "Level 1", "detail": "no advisory",
               "url": "https://www.safetravel.govt.nz/destinations/bulgaria"}}
    with pytest.raises(anchors.AnchorError, match="extreme"):
        anchors.parse_nz_safetravel(nz.replace('"normal"', '"extreme"'))
    nl = {"introduction": "<p>De kleurcode van het reisadvies voor Slowakije is groen. U kunt</p>"}
    assert anchors.parse_nl_bz(nl) == {"raw": "groen"}
    jp = ("<opendata><riskLevel4>0</riskLevel4><riskLevel3>0</riskLevel3>"
          "<riskLevel2>1</riskLevel2><riskLevel1>1</riskLevel1></opendata>")
    assert anchors.parse_jp_mofa(jp) == {"raw": "Level 2"}
    assert anchors.parse_jp_mofa(jp.replace(">1<", ">0<")) == {"raw": "no warning"}
    box = "<h2>Aktuální doporučení a varování</h2><p>{}</p><p>Celní a devizové předpisy</p>"
    cz = anchors.parse_cz_mzv
    assert cz(box.format("Nebylo nalezeno žádné aktuální upozornění nebo varování pro cesty."))[
        "raw"] == "žádné"
    assert cz(box.format("Ukrajina: Varování před cestami na celé území"))["raw"] == "varování"
    assert cz(box.format("Francie: bezpečnostní doporučení"))["raw"] == "upozornění"
    assert anchors.parse_dk_um("<p>Vi har ingen rejsevejledning for Slovakiet</p>") == {
        "raw": "ingen rejsevejledning"}
    assert anchors.parse_dk_um("<p>Gyldig: 22.10.2026 Vi fraråder alle rejser til: Hele landet")[
        "raw"] == "Vi fraråder alle rejser"
    with pytest.raises(anchors.AnchorError):
        anchors.parse_dk_um("<p>Gyldig: 22.10.2026 Something new</p>")


def test_travel_source_skips_its_own_country_and_keeps_last_values(monkeypatch):
    cfg = {"id": "de", "issuer": "DE", "name": "Auswärtiges Amt", "parser": "de_aa",
           "url": "https://x", "page": "https://x", "scale": ["keine Warnung",
           "Teilreisewarnung", "Reisewarnung"], "countries": "eu"}

    def down(url, **kw):
        raise anchors.FetchError("HTTP 503", 503)
    monkeypatch.setattr(anchors, "get", down)
    prev = {"anchor_de_sk": {"id": "anchor_de_sk", "country": "SK", "name": "Auswärtiges Amt",
                             "url": "https://x", "scale": cfg["scale"], "raw": "keine Warnung",
                             "level": 1, "normalized": 0.0, "as_of": NOW.isoformat(),
                             "status": "ok", "kind": "travel", "issuer": "DE"}}
    out = anchors.read_travel(cfg, ["DE", "SK"], {}, prev, NOW)
    assert [a.id for a in out] == ["anchor_de_sk"]  # never Germany on Germany
    assert out[0].status == "failed" and out[0].raw == "keine Warnung" and out[0].kind == "travel"


def test_failed_anchor_keeps_last_value():
    cfg = {"id": "anchor_be_ocam", "country": "BE", "name": "OCAM", "url": "https://o",
           "scale": ["faible", "moyen", "grave", "tresGrave"]}
    ok = anchors._reading(cfg, NOW, {"raw": "grave"})
    kept = anchors._failed(cfg, ok.model_dump(mode="json"), "FetchError: HTTP 503")
    assert kept.raw == "grave" and kept.status == "failed" and kept.as_of == NOW
    with pytest.raises(anchors.AnchorError, match="not on the scale"):
        anchors._reading(cfg, NOW, {"raw": "Grave"})


def test_diff_reports_level_and_wording_changes():
    cfg = {"id": "anchor_sk_sis", "country": "SK", "name": "SIS", "url": "https://s",
           "scale": ["1", "2", "3", "4"]}
    old = anchors._reading(cfg, NOW, {"raw": "2", "text_hash": "a"}).model_dump(mode="json")
    prev = {"anchors": [old], "sources": [{"id": "tasr", "status": "ok"}]}
    health = [source_health(SRC | {"id": "tasr"}, FetchResult("tasr", ok=False, error="x"),
                            {"last_success": NOW.isoformat()}, NOW)]
    d = fetching.diff(prev, [anchors._reading(cfg, NOW, {"raw": "2", "text_hash": "b"})], health)
    assert d.anchor_changes[0].value_to == "text changed"
    assert d.source_changes[0].value_from == "ok" and d.source_changes[0].value_to == "failed"
    d2 = fetching.diff(prev, [anchors._reading(cfg, NOW, {"raw": "3"})], [])
    assert (d2.anchor_changes[0].value_from, d2.anchor_changes[0].value_to) == ("2", "3")


def test_manual_anchor_dated_by_entry_and_goes_stale():
    cfg = {"id": "anchor_fr_vigipirate", "country": "FR", "name": "Vigipirate", "url": "https://f",
           "parser": "manual", "scale": ["vigilance", "vigilance renforcée", "alerte attentat"]}
    entry = {"anchor_fr_vigipirate": {"raw": "vigilance renforcée", "since": date(2026, 6, 22),
                                      "entered_on": date(2026, 10, 22)}}
    fresh = anchors._read_one(cfg, NOW, entry)
    assert fresh.status == "ok" and fresh.manual and fresh.as_of == datetime(2026, 10, 22, tzinfo=UTC)
    later = anchors._read_one(cfg, NOW + timedelta(days=181), entry)
    assert later.status == "stale" and "entered by hand on 2026-10-22" in later.error


# --- GDELT GKG -------------------------------------------------------------------------

def _gkg_zip(rows):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        lines = []
        for date, themes, locs in rows:
            cols = [""] * 27
            cols[1], cols[8], cols[10] = date, themes, locs
            lines.append("\t".join(cols))
        z.writestr("x.gkg.csv", "\n".join(lines))
    return buf.getvalue()


def test_gkg_counts_each_article_once_per_theme_and_country():
    raw = _gkg_zip([
        ("20261022091500", "TERROR,10;TERROR,99;KILL,5;TAX_X,1",
         "1#Slovakia#LO#LO#...#48.6#19.6#LO#5;4#Vienna, Austria#AU#AU09#...#48.2#16.3#-1#9"),
        ("20261022091500", "PROTEST,3", "1#Germany#GM#GM#...#51#9#GM#2"),
        ("20261022091500", "TAX_ONLY,1", "1#France#FR#FR#...#46#2#FR#1"),  # no listed theme
    ])
    counts, tones = gdelt_gkg.count_file(raw, {"TERROR", "KILL", "PROTEST"},
                                         {"LO": "SK", "AU": "AT", "GM": "DE"}, {"SK", "AT", "DE"})
    c = counts["2026-10-22"]
    assert c["TERROR"] == {"SK": 1, "AT": 1, "EU": 1, "ALL": 1}  # theme listed twice, counted once
    assert c["PROTEST"] == {"DE": 1, "EU": 1, "ALL": 1}
    assert "TAX_ONLY" not in c


def test_gkg_pending_files_stop_at_processed():
    newest = datetime(2026, 10, 22, 10, 0, tzinfo=UTC)
    done = {"20261022093000"}
    assert gdelt_gkg.pending_files(newest, done, timedelta(hours=16)) == ["20261022094500", "20261022100000"]
    assert len(gdelt_gkg.pending_files(newest, set(), timedelta(hours=1))) == 4


def test_merge_gkg_is_idempotent_and_prunes():
    from pipeline.store import state
    rec = {"file": "20261022091500", "counts": {"2026-10-22": {"TERROR": {"SK": 2}},
                                                "2026-05-01": {"TERROR": {"SK": 9}}}}
    b = state.merge_gkg({"schema_version": 1, "gkg": {"processed": [], "daily": {}}}, [rec], NOW)
    b = state.merge_gkg(b, [rec], NOW)
    assert b["gkg"]["daily"] == {"2026-10-22": {"TERROR": {"SK": 2}}}  # once; May pruned (>120 d)


# --- ReliefWeb -------------------------------------------------------------------------

RW_SRC = {"id": "reliefweb", "urls": ["https://api.reliefweb.int/v2/reports"],
          "reliefweb": {"limit": 100, "countries": ["UKR"]}}


def test_reliefweb_needs_appname(monkeypatch):
    monkeypatch.delenv("RELIEFWEB_APPNAME", raising=False)
    res = reliefweb.fetch(RW_SRC, NOW)
    assert not res.ok and "RELIEFWEB_APPNAME" in res.error


def test_reliefweb_posts_query_and_parses(monkeypatch):
    monkeypatch.setenv("RELIEFWEB_APPNAME", "MCSlovakia-threatresearch-x")
    seen = {}

    def fake_post(url, params=None, json=None, **kw):
        seen.update(params=params, json=json)
        body = {"count": 1, "data": [{"id": 1, "href": "h", "fields": {
            "title": "Ukraine: Flash Update", "url": "https://reliefweb.int/report/ukraine/x",
            "date": {"created": "2026-10-22T08:00:00+00:00"},
            "primary_country": {"name": "Ukraine", "iso3": "ukr"},
            "source": [{"name": "OCHA"}]}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    res = reliefweb.fetch(RW_SRC, NOW - timedelta(hours=12, microseconds=-123456))
    assert res.ok and res.items[0].title == "Ukraine: Flash Update"
    # ReliefWeb rejects microseconds and "Z" (HTTP 400), so the bound has neither.
    assert seen["json"]["filter"]["conditions"][0]["value"]["from"] == "2026-10-21T23:00:00+00:00"
    assert res.items[0].snippet == "Ukraine · OCHA" and res.items[0].published_at.hour == 8
    assert seen["params"] == {"appname": "MCSlovakia-threatresearch-x"}
    assert seen["json"]["filter"]["conditions"][1]["value"] == ["UKR"]


def test_reliefweb_unapproved_name_is_a_clear_failure(monkeypatch):
    monkeypatch.setenv("RELIEFWEB_APPNAME", "x")
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(
        403, text='{"error":{"message":"You are not using an approved appname."}}',
        request=httpx.Request("POST", url)))
    res = reliefweb.fetch(RW_SRC, NOW)
    assert not res.ok and res.http_status == 403 and "approved appname" in res.error


# --- Phase 3: prefilter and near-duplicates ---------------------------------------------

def _item(i, title, dom, lang="sk", hours=0, source_id="s", tier="B"):
    from pipeline.models import Item
    t = datetime(2026, 10, 22, 8, tzinfo=UTC) + timedelta(hours=hours)
    return Item(id=str(i), source_id=source_id, tier=tier, url=f"https://{dom}/{i}", title=title,
                lang=lang, published_at=t, fetched_at=t, snippet="", domain=dom)


def test_near_duplicates_fold_into_the_earliest():
    from pipeline.process.dedupe import dedupe
    out = dedupe([
        _item(1, "Polícia zadržala v Bratislave muža podozrivého z prípravy útoku", "teraz.sk"),
        _item(2, "Polícia v Bratislave zadržala muža podozrivého z prípravy útoku", "sme.sk", hours=2),
        _item(3, "Útok vo Viedni", "aktuality.sk", hours=1),
        _item(4, "Útok vo Viedni: polícia hľadá páchateľa ďalej", "pravda.sk", hours=3),
        _item(5, "Polícia v Bratislave zadržala muža podozrivého z prípravy útoku", "x.sk", hours=60),
    ])
    assert [o.id for o in out] == ["1", "3", "4", "5"]  # 5 is outside the 48 h window
    assert out[0].also_reported_by == ["sme.sk"]


def test_prefilter_keeps_official_and_matching_items():
    import yaml

    from pipeline.process.prefilter import prefilter
    cfg = yaml.safe_load((CONFIG / "keywords.yaml").read_text())["prefilter"]
    items = [_item(1, "Výbuch v Bratislave", "a.sk"), _item(2, "Recept na koláč", "b.sk"),
             _item(3, "Minister met counterpart", "minv.sk", source_id="minv", tier="A"),
             _item(4, "Warfarin study published", "c.com", lang="en")]
    kept = prefilter(items, {"minv": "official", "s": "slovak_press"}, cfg)
    assert [i.id for i in kept] == ["3", "1"]  # tier A first; recipe and warfarin dropped


# --- Phase 3: classification, geocoding, clustering ------------------------------------


def _label(i, key="arrest-bratislava-plot-2026-10-22", place=("Bratislava", "SK"), **kw):
    lab = {"id": str(i), "relevant": True, "domain": "terrorism", "event_type": "plot_disrupted",
           "ideology": "right_wing", "severity": 1, "sk_link": "direct", "countries": ["SK"],
           "places": [{"name": place[0], "country": place[1]}], "event_key": key,
           "summary_en": "Police in Bratislava detained a man suspected of planning an attack.",
           "summary_sk": "Polícia v Bratislave zadržala muža podozrivého z plánovania útoku.",
           "confidence": 0.9}
    return lab | kw


LLM_CFG = {"batch_size": 25, "budget": {"classify": 30}}


# --- LLM client error policy (simulated HTTP) ------------------------------------------


GEMINI_OK = {"candidates": [{"content": {"parts": [{"text": '{"items": []}'}]}}]}
GROQ_OK = {"choices": [{"message": {"content": '{"items": []}'}}]}


GEMINI_BROKEN = {"candidates": [{"content": {"parts": [{"text": '{"items": [{"id": "1", "rel'}]},
                                 "finishReason": "STOP"}]}  # as on 2026-10-25, 08:52 UTC


# --- GDELT through the hourly collector ------------------------------------------------


def test_gdelt_counts_as_ok_once_every_query_succeeded_across_runs():
    from pipeline.adapters.base import FetchResult
    qs = ["a", "b"]
    t1, t2 = NOW - timedelta(hours=1), NOW

    def res(ok_parts):
        return {"gdelt_doc": FetchResult(source_id="gdelt_doc", ok=ok_parts == qs,
                                         error=None if ok_parts == qs else "x: HTTP 429",
                                         parts=qs, parts_ok=ok_parts)}
    h1 = fetching.update_health({}, res(["a"]), t1)["gdelt_doc"]
    assert h1["last_success"] is None and "429" in h1["error"]  # b has never succeeded
    h2 = fetching.update_health({"gdelt_doc": h1}, res(["b"]), t2)["gdelt_doc"]
    assert h2["last_success"] == t1.isoformat()  # both have now succeeded; a is the older
    fresh = fetching.collected_health(
        [{"id": "gdelt_doc"}], [], {"gdelt_doc": h2}, NOW - timedelta(days=1), NOW)
    assert fresh["gdelt_doc"].ok


def test_gdelt_window_reaches_back_to_the_oldest_query_success():
    def h(*hours):
        return {"gdelt_doc": {"parts": {f"q{i}": (NOW - timedelta(hours=x)).isoformat()
                                        for i, x in enumerate(hours)}}}
    assert fetching.gdelt_since({}, NOW) == NOW - timedelta(hours=3)        # nothing yet
    assert fetching.gdelt_since(h(1, 2), NOW) == NOW - timedelta(hours=3)   # at least 3 h
    assert fetching.gdelt_since(h(1, 7), NOW) == NOW - timedelta(hours=7)   # missed hours
    assert fetching.gdelt_since(h(30), NOW) == NOW - timedelta(hours=24)    # at most a day


def test_theatre_tone_against_its_median():
    import yaml

    from pipeline.score import geopolitics
    cfg = yaml.safe_load((CONFIG / "scoring.yaml").read_text())
    spec = {"themes": ["ARMEDCONFLICT"], "countries": ["UA"]}
    days = [(NOW - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(20, 0, -1)]
    base = {"gkg": {"files_per_day": {d: 96 for d in days},
                    "daily": {d: {"ARMEDCONFLICT": {"UA": 10}} for d in days},
                    "tone": {d: {"ARMEDCONFLICT": {"UA": -40.0}} for d in days}}}
    base["gkg"]["tone"][days[-1]]["ARMEDCONFLICT"]["UA"] = -80.0  # yesterday: twice as negative
    t = geopolitics.tone(base, spec, NOW, cfg)
    assert (t.value, t.baseline_median) == (-8.0, -4.0)
    short = {"gkg": {k: {d: v for d, v in base["gkg"][k].items() if d in days[-5:]}
                     for k in base["gkg"]}}
    assert geopolitics.tone(short, spec, NOW, cfg) is None  # not enough history yet


# --- GTD aggregates ----------------------------------------------------------------------

def test_gtd_aggregates_count_slovakia_and_the_eu_and_refuse_unknown_names():
    from pipeline.tools import gtd_aggregates as g
    rows = [{"iyear": "1990", "country_txt": "West Germany (FRG)", "region_txt": "Western Europe",
             "nkill": "2"},
            {"iyear": "1992", "country_txt": "Czechoslovakia", "region_txt": "Eastern Europe",
             "nkill": ""},
            {"iyear": "2021", "country_txt": "Slovak Republic", "region_txt": "Eastern Europe",
             "nkill": "0"},
            {"iyear": "2021", "country_txt": "Norway", "region_txt": "Western Europe",
             "nkill": "8"},
            {"iyear": "2021", "country_txt": "Iraq", "region_txt": "Middle East & North Africa",
             "nkill": "5"}]
    out = g.aggregate(rows)
    assert out["data_ends"] == 2021 and len(out["EU"]) == 32  # 1990 to 2021, gaps as zero
    eu = {y["year"]: y for y in out["EU"]}
    assert eu[1990] == {"year": 1990, "incidents": 1, "deaths": 2}
    assert eu[1992]["incidents"] == 1 and eu[2021]["incidents"] == 1
    assert sum(y["incidents"] or 0 for y in out["SK"]) == 1  # Czechoslovakia is not Slovakia
    assert eu[1993] == {"year": 1993, "incidents": None, "deaths": None}  # lost, not zero
    assert out["SK"][0]["year"] == 1993  # Slovakia's series starts with the country
    with pytest.raises(SystemExit, match="Atlantis"):
        g.aggregate(rows + [{"iyear": "2000", "country_txt": "Atlantis",
                             "region_txt": "Western Europe", "nkill": "0"}])
