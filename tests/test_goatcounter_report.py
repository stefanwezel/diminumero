"""The GoatCounter usage report counts its six questions day by day.

Which languages are practised, where users come from, what language they use
the site in, which quiz types are popular, which features are used, who
practises what (one thing against another): each is a section of charts, and
the page counts every chart again for the days picked at its top. So the report carries per-day counts, and these tests sum them the
way the page does, over all days and over a few, from either source (the
hit-level CSV export, or GoatCounter's aggregate API when there's no export).
Six hand-made sessions make every count something to check by counting.
tests/e2e/test_usage_report.py drives the page itself.
"""

import csv
import json
import re
from datetime import date, datetime, timedelta, timezone

import pytest

from tools import goatcounter_report as gr

COLUMNS = [
    "2Path",
    "Title",
    "Event",
    "UserAgent",
    "Browser",
    "System",
    "Session",
    "Bot",
    "Referrer",
    "Referrer scheme",
    "Screen size",
    "Location",
    "FirstVisit",
    "Date",
]
SIGN_IN = "dev-x.eu.auth0.com"


def visit(session, day, location, referrer, *paths):
    """One session's rows; a (path, referrer) pair overrides a page's referrer."""
    rows = []
    for i, path in enumerate(paths):
        ref = referrer if i == 0 else "diminumero.com"
        if isinstance(path, tuple):
            path, ref = path
        rows.append(
            [path, "t", "false", "ua", "Firefox 133", "Android 14", session, "0"]
            + [ref, "h", "390,844,3", location, str(i == 0).lower()]
            + [f"{day}T10:{i:02d}:00Z"]
        )
    return rows


SESSIONS = [
    # Before the site reported its UI language on every page.
    visit(
        "s1",
        "2026-11-02",
        "DE",
        "www.google.com",
        "/",
        "/es",
        "/es/numbers",
        "/es/quiz/advanced",
        "/es/quiz/advanced",
        "/es/results",
    ),
    # A drill page counted with ?hl=: reporting began this day.
    visit("s2", "2026-11-03", "US", "", "/de/listening?hl=de", "/de/listen?hl=de"),
    visit("s3", "2026-11-03", "GB", "www.reddit.com", "/fr/conjugate/practice?hl=fr"),
    # A friend challenge's round runs on the drill routes.
    visit(
        "s4",
        "2026-11-04",
        "DE",
        "",
        "/challenge/link",
        "/es/quiz/easy",
        "/challenge/link",
    ),
    visit("s5", "2026-11-04", "US", "www.google.com", "/es/numbers/1-100"),
    visit(
        "s6",
        "2026-11-04",
        "AT",
        "",
        "/",
        ("/cards", SIGN_IN),
        "/cards/practice",
        "/cards/practice/results",
    ),
]
# Every session above, counted by hand, over all four days.
COUNTS = {
    "lang_practised": {"Spanish": 2, "German": 1, "French": 1},
    "countries": {"Germany": 2, "United States": 2, "United Kingdom": 1, "Austria": 1},
    "sources": {"Direct / no referrer": 3, "Search engines": 2, "Social & forums": 1},
    # From 3 November only: s1 didn't say its language, so it isn't English.
    "ui": {"English": 3, "German": 1, "French": 1},
    # Where the page doesn't say, English is assumed: s1 too, and on any day.
    "ui_assumed": {"English (assumed)": 4, "German": 1, "French": 1},
    "quiz_outcome": {
        "Numbers · Advanced\tFinished": 1,
        "Listening\tNot finished": 1,
        "Verb conjugation\tNot finished": 1,
        # The challenge's round ends on the challenge's page.
        "Numbers · Easy\tNot finished": 1,
        "Index cards\tFinished": 1,
    },
    "features": {
        "Number drills": 2,
        "Listening": 1,
        "Verb conjugation": 1,
        "Index cards": 1,
        "Friend challenges": 1,
        "Number lists (1-100, 1-1000)": 1,
        "Signed in": 1,
    },
    # Who practises what: "row\tcolumn". s5 only read a number list.
    "country_lang": {
        "Germany\tSpanish": 2,
        "United States\tGerman": 1,
        "United Kingdom\tFrench": 1,
    },
    # From 3 November only, as "ui": s1 is in no row.
    "ui_lang": {"German\tGerman": 1, "French\tFrench": 1, "English\tSpanish": 1},
    "source_lang": {
        "Search engines\tSpanish": 1,
        "Direct / no referrer\tGerman": 1,
        "Social & forums\tFrench": 1,
        "Direct / no referrer\tSpanish": 1,
    },
    # Every session above was on the same phone.
    "device_quiz": {
        "Numbers · Advanced\tPhone": 1,
        "Listening\tPhone": 1,
        "Verb conjugation\tPhone": 1,
        "Numbers · Easy\tPhone": 1,
        "Index cards\tPhone": 1,
    },
}


def write_export(directory):
    cache = directory / "stefanwezel"
    cache.mkdir(parents=True)
    with (cache / "hits.csv").open("w", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(COLUMNS)
        for rows in SESSIONS:
            writer.writerows(rows)


def page_data(html):
    """The data the report page reads, as it reads it."""
    blob = re.search(
        r'<script id="report-data" type="application/json">(.*?)</script>', html, re.S
    ).group(1)
    return json.loads(blob)


def summed(data, dim, start=None, end=None):
    """A dim's labels over [start, end], as the page's sumDim() adds them."""
    first = date.fromisoformat(data["first"])
    lo = (date.fromisoformat(start) - first).days if start else 0
    hi = (date.fromisoformat(end) - first).days if end else len(data["totals"])
    out = {}
    for label, pairs in data["dims"].get(dim, {}).items():
        n = sum(c for i, c in zip(pairs[::2], pairs[1::2]) if lo <= i <= hi)
        if n:
            out[label] = n
    return out


@pytest.fixture
def languages(monkeypatch):
    monkeypatch.setattr(gr, "LANGUAGES", gr.load_language_names())


def test_the_export_report_counts_each_question_per_day(tmp_path, capsys):
    write_export(tmp_path)

    assert gr.main(["--offline", "--days", "0", "--out", str(tmp_path)]) == 0

    terminal = capsys.readouterr().out
    assert "6 sessions from 02 Nov 2026" in terminal
    html = (tmp_path / "report.html").read_text()
    data = page_data(html)
    assert data["source"] == "export" and data["unit"] == "sessions"
    assert data["first"] == "2026-11-02"
    assert data["totals"][:3] == [1, 2, 3]
    assert data["uiSince"] == "2026-11-03"
    for dim, expected in COUNTS.items():
        assert summed(data, dim) == expected, dim

    # Picking days counts again: 4 November alone.
    assert summed(data, "lang_practised", "2026-11-04", "2026-11-04") == {"Spanish": 1}
    assert summed(data, "countries", "2026-11-03", "2026-11-03") == {
        "United States": 1,
        "United Kingdom": 1,
    }

    # The six questions are the first six sections, each with its charts,
    # and nothing answers them in prose any more.
    sections = [(s["id"], s.get("number")) for s in data["sections"]]
    assert sections[:6] == [
        ("languages", 1),
        ("origin", 2),
        ("ui-language", 3),
        ("quizzes", 4),
        ("features", 5),
        ("who", 6),
    ]
    assert all(s.get("number") is None for s in data["sections"][6:])
    assert all(s["charts"] for s in data["sections"])
    charts = {c["id"]: c for s in data["sections"] for c in s["charts"]}
    assert "kpi" not in html and "five questions" not in html.lower()
    # A pie only where the parts make a whole.
    assert charts["lang-practised"]["pie"] and charts["countries"]["pie"]
    assert charts["quizzes"]["pie"] and charts["ui"]["pie"]
    assert not charts["features"]["pie"] and not charts["funnel"]["pie"]
    assert charts["search-ui"]["needs_ui_since"]
    # One thing against another, as tables of counts or shares; the
    # session-based ones only from the export.
    who = [c["id"] for c in data["sections"][5]["charts"]]
    assert who == ["country-lang", "ui-lang", "source-lang", "device-quiz"]
    assert {charts[c]["kind"] for c in who} == {"matrix"}
    assert charts["ui-lang"]["needs_ui_since"]
    assert not charts["country-lang"]["breakdown"]
    # Every dim a chart reads is in the data.
    dims = {c["dim"] for c in charts.values() if c["dim"]}
    dims |= {x["dim"] for c in charts.values() for x in c.get("extra_columns", [])}
    dims |= {x["dim"] for c in charts.values() for x in c.get("columns", [])}
    assert dims - {"ui"} <= set(data["dims"])


def test_the_report_opens_on_the_last_days_asked_for(tmp_path):
    write_export(tmp_path)
    gr.main(["--offline", "--days", "2", "--out", str(tmp_path)])

    data = page_data((tmp_path / "report.html").read_text())
    # The data still holds every day; the page opens on the last two.
    assert data["first"] == "2026-11-02"
    assert data["defaultTo"] == data["last"]
    assert date.fromisoformat(data["defaultFrom"]) == (
        date.fromisoformat(data["last"]) - gr.timedelta(1)
    )


def test_labels_cannot_close_the_data_script(tmp_path):
    write_export(tmp_path)
    with (tmp_path / "stefanwezel" / "hits.csv").open("a", newline="") as fh:
        csv.writer(fh, lineterminator="\n").writerows(
            visit("s7", "2026-11-04", "FR", "", "/</script><b>x ")
        )
    gr.main(["--offline", "--days", "0", "--out", str(tmp_path)])

    html = (tmp_path / "report.html").read_text()
    assert "</script><b>" not in html and " " not in html
    assert "/</script><b>x " in page_data(html)["paths"]


def api_raw(**paths):
    return {
        "totals": {"2026-11-01": 40, "2026-11-02": 10},
        "hourly": {"2026-11-01": [0] * 9 + [40] + [0] * 14},
        "paths": {
            "/": {"2026-11-01": 10},
            "/es/quiz/easy": {"2026-11-01": 4},
            "/es/quiz/hardcore": {"2026-11-01": 2},
            "/de/listening": {"2026-11-01": 30},
            "/de/listen": {"2026-11-02": 1},
            "/es?hl=de": {"2026-11-01": 3},
            **paths,
        },
        "days": {
            "2026-11-01": {
                "toprefs": [
                    ["Google", "Google", "g", 5],
                    ["", SIGN_IN, "h", 2],
                    ["", "", "o", 33],
                ],
                "locations": [["DE", "Germany", "", 6], ["JP", "Japan", "", 4]],
                "browsers": [["", "Firefox", "", 10]],
                "systems": [["", "Android", "", 10]],
                "sizes": [["phone", "Phones", "", 10]],
                # The same countries again, for each language practised
                # that day or either side (German, on 2 November).
                gr.PRACTICE_LOCATIONS: {
                    "es": [["DE", "Germany", "", 5], ["JP", "Japan", "", 1]],
                    "de": [],
                },
            }
        },
    }


def test_the_api_report_counts_visits_per_day(languages):
    data = gr.data_from_api(api_raw(), date(2026, 11, 3), [])

    assert data.unit == "visits" and data.totals == [40, 10, 0]
    c = data.counts
    assert c.sum("lang_practised") == {"Spanish": 6, "German": 1}
    assert c.sum("lang_practised", date(2026, 11, 2), date(2026, 11, 2)) == {
        "German": 1
    }
    assert c.sum("quiz_reached") == {
        "Numbers · Easy": 4,
        "Numbers · Hardcore": 2,
        "Listening": 1,
    }
    # Only referred visits: a page without a referrer is mostly a click inside the site.
    assert c.sum("sources") == {"Search engines": 5, "Back from sign-in": 2}
    assert c.sum("features")["Signed in"] == 2
    assert c.sum("countries") == {"Germany": 6, "Japan": 4}
    assert c.sum("country_lang") == {"Germany\tSpanish": 5, "Japan\tSpanish": 1}
    # 2 November's weren't read at all: neither its countries nor its split.
    assert data.unread_days == [date(2026, 11, 2)]
    assert data.unread_language_days == [date(2026, 11, 2)]
    assert c.sum("devices") == {"Phones": 10}
    assert c.sum("heat") == {"6,9": 40}  # a Sunday, 9:00
    # Only a translated page's own address says its language: English assumed.
    assert data.ui_since is None
    assert c.sum("ui_assumed") == {"English (assumed)": 47, "German": 3}
    assert not c.sum("ui") and not c.sum("ui_lang")


def test_the_api_report_counts_english_from_the_day_every_page_says(languages):
    data = gr.data_from_api(
        api_raw(**{"/es/quiz/easy?hl=uk": {"2026-11-02": 1}}), date(2026, 11, 3), []
    )

    assert data.ui_since == date(2026, 11, 2)
    assert data.counts.sum("ui") == {"English": 1, "Ukrainian": 1}
    # The question pages of each language, by the language they were shown in.
    assert data.counts.sum("ui_lang") == {
        "Ukrainian\tSpanish": 1,
        "English\tGerman": 1,
    }


class FakeGoatCounter:
    """The API's answers for a few days, and a log of what was asked:
    (path, day, the path IDs it was limited to)."""

    def __init__(self, days, limit=None, pages=None):
        self.days = days
        self.asked = []
        self.limit = limit  # requests until GoatCounter's rate limit
        self.windows = set()  # (start, end) of every day's breakdowns
        # path -> (its ID, the days it had visits); Spanish drills every day.
        self.pages = pages or {"/es/quiz/easy": (1, days)}

    def json(self, method, path, params=None):
        if self.limit is not None and len(self.asked) >= self.limit:
            raise gr.ApiError(429, "rate limited exceeded", 1500.0)
        self.asked.append(
            (path, params.get("start", "")[:10], params.get("include_paths"))
        )
        if path not in ("/stats/total", "/stats/hits"):
            self.windows.add((params["start"], params["end"]))
        if path == "/stats/total":
            stats = [
                {"day": d, "daily": 3, "hourly": [3] + [0] * 23} for d in self.days
            ]
            return 200, {"stats": stats}
        if path == "/stats/hits":
            hits = [
                {
                    "path": page,
                    "path_id": path_id,
                    "stats": [{"day": d, "daily": 3} for d in days],
                }
                for page, (path_id, days) in self.pages.items()
            ]
            return 200, {"hits": hits, "more": False}
        return 200, {"stats": [{"id": "DE", "name": "Germany", "count": 3}]}

    def breakdown_days(self):
        """The days whose countries were asked for, of every page."""
        return [
            d for path, d, only in self.asked if path == "/stats/locations" and not only
        ]

    def split(self):
        """(day, path IDs) of each request for one language's countries."""
        return {(d, only) for path, d, only in self.asked if only}


def test_the_api_asks_for_each_finished_day_once(tmp_path, languages):
    cache = gr.ApiCache(tmp_path)
    days = ["2026-11-01", "2026-11-02", "2026-11-05", "2026-11-06"]
    gc = FakeGoatCounter(days)
    raw = gr.fetch_api(gc, cache, date(2026, 11, 6), lambda _: None)

    assert sorted(gc.breakdown_days()) == days
    # Each of them that day alone (see the test below).
    assert gc.windows == {(f"{d}T12:00:00Z", f"{d}T12:00:00Z") for d in days}
    # And once more each, for Spanish's countries, from its question pages.
    assert gc.split() == {(d, "1") for d in days}
    assert raw["paths"] == {"/es/quiz/easy": {d: 3 for d in days}}

    # The next run asks again only for the days that may still have grown.
    gc = FakeGoatCounter([*days, "2026-11-07"])
    raw = gr.fetch_api(gc, cache, date(2026, 11, 7), lambda _: None)
    assert sorted(gc.breakdown_days()) == ["2026-11-06", "2026-11-07"]
    assert gc.split() == {("2026-11-06", "1"), ("2026-11-07", "1")}
    data = gr.data_from_api(raw, date(2026, 11, 7), [])
    assert data.counts.sum("countries") == {"Germany": 15}
    assert data.counts.sum("country_lang") == {"Germany\tSpanish": 15}
    assert cache.has_data()


def test_a_days_breakdowns_are_that_day_alone(tmp_path):
    """GoatCounter reads a window as dates in the time zone set in its
    settings, end included: a day's window ending at the next midnight UTC
    took in the next day too, so every count was two days'. Noon UTC is the
    same date from UTC-11 to UTC+11, and a cache read the old way is read
    again rather than reported."""
    assert gr._api_day(date(2026, 12, 10)) == {
        "start": "2026-12-10T12:00:00Z",
        "end": "2026-12-10T12:00:00Z",
    }
    cache = gr.ApiCache(tmp_path)
    tmp_path.joinpath("api.json").write_text(
        json.dumps({"version": 1, "totals": {"2026-12-10": 28}, "days": {}})
    )
    assert cache.load() == {} and not cache.has_data()


def test_countries_are_split_by_language_a_day_and_its_neighbours(tmp_path, languages):
    """Which languages each country practises: countries again from each
    language's question pages, one request per language and day. GoatCounter
    may count a page's day in another time zone than its countries', so a day
    is asked for the languages practised either side of it too. Days read
    before the report split them ask only for the split."""
    cache = gr.ApiCache(tmp_path)
    days = ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-10"]
    pages = {
        "/": (9, days),
        "/es/quiz/easy": (1, ["2026-11-01"]),
        "/es/quiz/hardcore?hl=de": (2, ["2026-11-02"]),
        "/es/numbers": (5, days),  # a setup screen: not practising
        "/de/listen": (3, ["2026-11-03"]),
    }
    cache.save({"days": {d: {p: [] for p in gr.API_DAY_PAGES} for d in days[:3]}})
    gc = FakeGoatCounter(days, pages=pages)
    raw = gr.fetch_api(gc, cache, date(2026, 11, 20), lambda _: None)

    # Only 10 November's breakdowns were missing; nothing is practised near it.
    assert gc.breakdown_days() == ["2026-11-10"]
    spanish, german = "1,2", "3"
    assert gc.split() == {
        ("2026-11-01", spanish),
        ("2026-11-02", spanish),
        ("2026-11-02", german),
        ("2026-11-03", spanish),
        ("2026-11-03", german),
    }
    data = gr.data_from_api(raw, date(2026, 11, 20), [])
    assert data.counts.sum("country_lang") == {
        "Germany\tSpanish": 9,
        "Germany\tGerman": 6,
    }
    assert not data.unread_days and not data.unread_language_days

    # Read once, a finished day isn't asked for again.
    gc = FakeGoatCounter(days, pages=pages)
    gr.fetch_api(gc, cache, date(2026, 11, 20), lambda _: None)
    assert not gc.breakdown_days() and not gc.split()


def test_a_rate_limit_keeps_the_newest_days_and_waits_until_it_lifts(
    tmp_path, languages, monkeypatch
):
    now = [datetime(2026, 11, 4, 10, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(gr, "_utcnow", lambda: now[0])
    cache = gr.ApiCache(tmp_path)
    days = ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"]
    # Totals, paths, then two days' five breakdowns and Spanish's countries:
    # the limit falls on the third, and GoatCounter says to come back in 25
    # minutes.
    log = []
    gc = FakeGoatCounter(days, limit=2 + 2 * (len(gr.API_DAY_PAGES) + 1))
    raw = gr.fetch_api(gc, cache, date(2026, 11, 4), log.append)

    lifts = now[0] + timedelta(minutes=25)
    assert sorted(raw["days"]) == ["2026-11-03", "2026-11-04"]
    assert (
        f"2 days still to read; run again after {lifts.astimezone():%H:%M}" in (log[-1])
    )
    data = gr.data_from_api(raw, date(2026, 11, 4), [])
    assert data.unread_days == [date(2026, 11, 1), date(2026, 11, 2)]
    assert data.unread_language_days == data.unread_days
    assert data.limit_lifts == lifts
    assert data.counts.sum("countries") == {"Germany": 6}
    assert any(
        f"Run the report again after {lifts.astimezone():%H:%M}" in note
        for note in data.notes
    )

    # Until then a run asks nothing: GoatCounter would only refuse it.
    now[0] += timedelta(minutes=24)
    gc = FakeGoatCounter(days)
    with pytest.raises(gr.ApiError) as refused:
        gr.fetch_api(gc, cache, date(2026, 11, 4), log.append)
    assert refused.value.status == 429 and not gc.asked
    assert "rate limit lasts until" in str(refused.value)

    # Afterwards it reads the rest, and the days that may still have grown.
    now[0] += timedelta(minutes=2)
    gc = FakeGoatCounter(days)
    raw = gr.fetch_api(gc, cache, date(2026, 11, 4), log.append)
    assert gc.breakdown_days() == [
        "2026-11-04",
        "2026-11-03",
        "2026-11-02",
        "2026-11-01",
    ]
    data = gr.data_from_api(raw, date(2026, 11, 4), [])
    assert not data.unread_days and data.limit_lifts is None
    assert not data.unread_language_days


def test_a_rate_limit_on_the_first_request_is_remembered_too(
    tmp_path, languages, monkeypatch
):
    now = datetime(2026, 11, 4, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(gr, "_utcnow", lambda: now)
    cache = gr.ApiCache(tmp_path)
    cache.save({"totals": {"2026-11-01": 3}, "days": {}})
    with pytest.raises(gr.ApiError):
        gr.fetch_api(FakeGoatCounter([], limit=0), cache, date(2026, 11, 4), print)

    assert gr.limit_lifts(cache.load()) == now + timedelta(minutes=25)
    # What was cached is still there to report from.
    assert cache.load()["totals"] == {"2026-11-01": 3}


def test_card_practice_has_a_results_page_of_its_own(languages):
    page = gr.classify("/cards/practice/results", gr.LANGUAGES)
    assert page.section == "card_results"
    assert gr.quiz_type(gr.classify("/cards/practice", gr.LANGUAGES)) == "Index cards"
    assert gr.quiz_type(gr.classify("/es/quiz/hardcore?hl=de", gr.LANGUAGES)) == (
        "Numbers · Hardcore"
    )
    assert gr.quiz_type(page) is None
