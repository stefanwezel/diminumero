# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "python-dotenv",
# ]
# ///
"""Break down how diminumero is used, from its GoatCounter data.

The report answers six questions, each with charts: which languages are
practised, where users come from (countries and traffic sources), what
language they use the site in, which quiz types are popular, which features
are used, and who practises what: tables of one thing against another
(languages by country, by the site's language and by traffic source; quiz
types by device). More detail follows: visits over time, journeys, devices,
every path.

It is one HTML page holding everything GoatCounter has, counted per day: pick
the days at its top (presets, a date range, the arrows, or drag across the
strip of daily counts) and every chart is counted again for those days. Charts
whose parts make a whole switch between bars and a pie, one at a time or all
at once, and every chart can be shown as a table. The range and those choices
are kept in the page's URL, so a view can be bookmarked.

GoatCounter's dashboard lists raw paths. This groups them into the site's own
sections (number drills, reference pages, Learn pages, verbs, cards, friend
challenges) and by the language being learned. From the hit-level CSV export
it also follows each visit from where it landed to where it left: entry pages,
the number-drill funnel, common journeys, what people do after landing.

Setup: in GoatCounter, open your name in the top menu → API, create a key that
may read statistics and export, and add it to .env (gitignored):

    GOATCOUNTER_API_KEY=...

Usage:
    uv run tools/goatcounter_report.py                  # opens on the last 90 days
    uv run tools/goatcounter_report.py --days 0         # opens on everything
    uv run tools/goatcounter_report.py --offline        # re-render what's cached
    uv run tools/goatcounter_report.py --source api     # aggregate API only, no sessions
    uv run tools/goatcounter_report.py --tz Europe/Berlin --open

Output: build/goatcounter/report.html, built from goatcounter_report.html
beside this script. What it reads is cached in build/goatcounter/<site>/
(gitignored, like all of build/): the export as hits.csv, grown incrementally
from the last exported hit (GoatCounter allows one export an hour, so a re-run
within the hour re-renders the cached data), the API's answers as api.json.

If the export can't be made (the key lacks the permission, or the site doesn't
keep individual pageviews), the report falls back to the aggregate stats API:
the same breakdown by section, language, referrer and device, counted as
visits rather than sessions, without the session-based parts. The API gives
referrers, countries, browsers and screen sizes only for a whole window, so
those are asked for one day at a time, and countries once more per language
practised that day: a first run takes a few seconds per day with visits, and
later runs ask only for the days since.

What GoatCounter can't see: visitors whose ad blocker drops count.js, and
anything inside a page after it loaded (a Listening round's questions after
the first; until December 2026 the whole round, which quiz_listen.js now counts
itself). `flask quiz-stats` counts number drills server-side and is the
authority on how many were actually answered.

The UI language comes from ?hl= on the counted paths: the site adds it to
every page shown in another language than English (templates/base.html, since
December 2026). On days before that only a translated page's own address
carries one, so a page without one is counted as "English (assumed)": English
is the default and nothing detects the browser's language, so that is nearly
always right, but a visitor who switched language during a drill had their
questions counted without one.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import importlib.util
import io
import json
import math
import os
import re
import sys
import time
import webbrowser
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SITE = (
    "stefanwezel"  # templates/base.html counts to stefanwezel.goatcounter.com
)
DEFAULT_OUT = REPO_ROOT / "build" / "goatcounter"
EXPORT_COOLDOWN = timedelta(hours=1)  # GoatCounter: one export an hour
EXPORT_TIMEOUT_S = 600
API_MIN_INTERVAL_S = 0.26  # GoatCounter allows 4 requests a second
API_DAYS_WHEN_ALL = 730  # --days 0 in API mode: the API needs a start date

# The CSV export's columns this script reads (format version 2).
EXPORT_VERSION = "2"
REQUIRED_COLUMNS = (
    "Path",
    "Event",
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
)


# ---------------------------------------------------------------------------
# The site's map: which path is which part of diminumero
# ---------------------------------------------------------------------------

# key -> (label, group). Groups are what the per-language table splits by.
SECTIONS: dict[str, tuple[str, str]] = {
    "landing": ("Landing page", "Browse"),
    "menu": ("Language menu", "Browse"),
    "numbers_setup": ("Number drill setup", "Number drills"),
    "number_drill": ("Number drill", "Number drills"),
    "listening_setup": ("Listening setup", "Number drills"),
    "listening_drill": ("Listening drill", "Number drills"),
    "drill_results": ("Drill results", "Number drills"),
    "reference": ("Number list (1-100 / 1-1000)", "Read"),
    "learn_numbers": ("Learn: numbers", "Read"),
    "cheat_sheet": ("Verb cheat sheet", "Read"),
    "learn_verbs": ("Learn: verbs", "Read"),
    "worksheet": ("Printable worksheet", "Read"),
    "verbs": ("Verb list", "Verbs"),
    "verb_drill": ("Verb drill", "Verbs"),
    "verb_results": ("Verb drill results", "Verbs"),
    "cards": ("Index cards", "Cards"),
    "card_drill": ("Index-card practice", "Cards"),
    "card_results": ("Index-card results", "Cards"),
    "challenge": ("Friend challenge", "Challenge"),
    "info": ("About & legal", "Other"),
    "other": ("Unrecognised path", "Other"),
}
DRILL_SECTIONS = {"number_drill", "listening_drill", "verb_drill", "card_drill"}
NUMBER_DRILL_SECTIONS = {"number_drill", "listening_drill"}
NUMBER_PRACTICE_SECTIONS = {"numbers_setup", "listening_setup"} | NUMBER_DRILL_SECTIONS
FINISHED_SECTIONS = {"drill_results", "verb_results", "card_results"}
READ_SECTIONS = {k for k, (_, g) in SECTIONS.items() if g == "Read"}

# Sub-paths under /<lang_code>/ (see "URL Route Structure" in CLAUDE.md).
LANG_SUBPAGES: dict[str, tuple[str, str | None]] = {
    "": ("menu", None),
    "numbers": ("numbers_setup", None),
    "conjugation-cheat-sheet": ("cheat_sheet", None),
    "quiz/easy": ("number_drill", "Easy"),
    "quiz/advanced": ("number_drill", "Advanced"),
    "quiz/hardcore": ("number_drill", "Hardcore"),
    "listening": ("listening_setup", None),
    "listen": ("listening_drill", "Listening"),
    "results": ("drill_results", None),
    "learn": ("learn_numbers", None),
    "learn/conjugations": ("learn_verbs", None),
    "worksheet": ("worksheet", None),
    "conjugate": ("verbs", None),
    "conjugate/practice": ("verb_drill", None),
    "conjugate/practice/results": ("verb_results", None),
}
REFERENCE_RE = re.compile(r"numbers/\d+-\d+")

# Question 4: the kinds of quiz, in the order the report lists them. A friend
# challenge runs on the drill routes, so its rounds count as their quiz type.
QUIZ_TYPES = (
    "Numbers · Easy",
    "Numbers · Advanced",
    "Numbers · Hardcore",
    "Listening",
    "Verb conjugation",
    "Index cards",
)
QUIZ_TYPE_OF_SECTION = {
    "listening_drill": "Listening",
    "verb_drill": "Verb conjugation",
    "card_drill": "Index cards",
}

# Question 1: a language counts as practised in a session that reached one of
# its question pages, of these kinds.
PRACTICE_KINDS = {
    "number_drill": "Numbers",
    "listening_drill": "Listening",
    "verb_drill": "Verbs",
}

# Question 5: what counts as using each feature, by the sections it is made of.
# A drill counts from its first question page, not its setup screen.
FEATURES: tuple[tuple[str, frozenset[str]], ...] = (
    ("Number drills", frozenset({"number_drill"})),
    ("Listening", frozenset({"listening_drill"})),
    ("Verb conjugation", frozenset({"verbs", "verb_drill"})),
    ("Index cards", frozenset({"cards", "card_drill"})),
    ("Friend challenges", frozenset({"challenge"})),
    ("Learn pages", frozenset({"learn_numbers", "learn_verbs"})),
    ("Number lists (1-100, 1-1000)", frozenset({"reference"})),
    ("Verb cheat sheets", frozenset({"cheat_sheet"})),
    ("Printable worksheets", frozenset({"worksheet"})),
)
SIGNED_IN = "Signed in"  # from the referrer: the page after Auth0's login

# Question 3: the site reports the UI language a page was shown in as ?hl= on
# the counted path (templates/base.html). Before it did, only a translated
# page's own ?hl= address said so. These pages never have ?hl= in their real
# address, so the first of them counted with one marks when reporting began.
UNLOCALIZED_SECTIONS = DRILL_SECTIONS | FINISHED_SECTIONS | {"challenge"}
# A page that didn't say its language, before the site reported it on every
# page: English is the default and nothing detects the browser's language, so
# that is nearly always English. Not always: a visitor who switched language
# during a drill had their questions and results counted without one.
ASSUMED_ENGLISH = "English (assumed)"
UI_LANGUAGE_NAMES = {
    "en": "English",
    "de": "German",
    "es": "Spanish",
    "it": "Italian",
    "fr": "French",
    "pt": "Portuguese",
    "ar": "Arabic",
    "uk": "Ukrainian",
    "cy": "Welsh",
}


def load_language_names() -> dict[str, str]:
    """code -> English name, read from languages/config.py without importing the app.

    Loading the file on its own skips languages/__init__.py, which pulls in the
    number decks. A failure only costs the names: paths then match any
    two-letter prefix.
    """
    path = REPO_ROOT / "languages" / "config.py"
    try:
        spec = importlib.util.spec_from_file_location("_diminumero_langs", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return {
            code: info.get("name", code)
            for code, info in module.AVAILABLE_LANGUAGES.items()
        }
    except Exception as exc:  # noqa: BLE001 — names are a nicety
        print(f"note: couldn't read language names ({exc})", file=sys.stderr)
        return {}


@dataclass(frozen=True)
class Page:
    section: str
    lang: str | None = None  # the language being learned
    mode: str | None = None  # number-drill mode
    hl: str | None = None  # the ?hl= UI-language version


def classify(path: str, languages: dict[str, str]) -> Page:
    """Which part of the site a counted path is.

    count.js reports the canonical URL, which keeps only `?hl=`, so a shared
    preset link counts as its config screen (/es/numbers) and every friend
    challenge page as the fixed /challenge/link.
    """
    raw, _, query = path.partition("?")
    hl = (parse_qs(query).get("hl") or [None])[0]
    parts = [p for p in raw.split("/") if p]
    if not parts:
        return Page("landing", hl=hl)
    head, rest = parts[0], "/".join(parts[1:])
    if head == "challenge":
        return Page("challenge", hl=hl)
    if head == "cards":
        if rest == "practice/results":
            return Page("card_results", hl=hl)
        practice = bool(parts[1:]) and parts[1] == "practice"
        return Page("card_drill" if practice else "cards", hl=hl)
    if head in ("privacy", "about", "imprint"):
        return Page("info", hl=hl)
    is_lang = head in languages if languages else bool(re.fullmatch(r"[a-z]{2}", head))
    if is_lang:
        if rest in LANG_SUBPAGES:
            section, mode = LANG_SUBPAGES[rest]
            return Page(section, head, mode, hl)
        if REFERENCE_RE.fullmatch(rest):
            return Page("reference", head, hl=hl)
        return Page("other", head, hl=hl)
    return Page("other", hl=hl)


def section_label(key: str) -> str:
    return SECTIONS[key][0]


# ---------------------------------------------------------------------------
# Referrers, devices, countries
# ---------------------------------------------------------------------------

DIRECT = "Direct / no referrer"
# Order matters: AI assistants and classrooms live on google./microsoft.
# hosts that the search rule would otherwise claim.
REFERRER_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("This site", re.compile(r"diminumero|^localhost$|^127\.0\.0\.1$")),
    # Coming back from logging in (Auth0, and the identity providers behind it)
    # lands on /callback: a round trip, not someone arriving from Google.
    (
        "Back from sign-in",
        re.compile(
            r"\.auth0\.com$|^accounts\.google\.[a-z.]+$|^appleid\.apple\.com$|"
            r"^login\.(live|microsoftonline)\.com$"
        ),
    ),
    (
        "AI assistants",
        re.compile(
            r"(^|\.)(chatgpt\.com|openai\.com|perplexity\.ai|claude\.ai|"
            r"gemini\.google\.com|bard\.google\.com|copilot\.microsoft\.com|"
            r"you\.com|phind\.com|deepseek\.com|chat\.mistral\.ai|grok\.com|meta\.ai)$"
        ),
    ),
    (
        "Classrooms & schools",
        re.compile(
            r"(^|\.)(classroom\.google\.com|teams\.microsoft\.com|teams\.live\.com|"
            r"instructure\.com|schoology\.com|padlet\.com|blackboard\.com|"
            r"itslearning\.com)$|moodle|\.edu$|\.edu\.[a-z]+$|\.ac\.[a-z]+$|\.sch\.uk$"
        ),
    ),
    (
        "Email",
        re.compile(
            r"(^|\.)mail\.|webmail|^com\.google\.android\.gm$|"
            r"outlook\.(live|office|office365)\.com$"
        ),
    ),
    (
        "Search engines",
        re.compile(
            r"(^|\.)(google|bing|duckduckgo|yahoo|yandex|ecosia|baidu|qwant|"
            r"startpage|naver|seznam|kagi|mojeek|sogou|aol|daum|ask)(\.[a-z]{2,3})+$|"
            r"(^|\.)search\.brave\.com$|googlequicksearchbox"
        ),
    ),
    (
        "Social & forums",
        re.compile(
            r"(^|\.)(reddit\.com|redd\.it|facebook\.com|fb\.com|instagram\.com|"
            r"t\.co|twitter\.com|x\.com|linkedin\.com|lnkd\.in|youtube\.com|"
            r"youtu\.be|tiktok\.com|threads\.net|discord\.com|discord\.gg|t\.me|"
            r"telegram\.org|whatsapp\.com|news\.ycombinator\.com|bsky\.app|"
            r"quora\.com|vk\.com|pinterest(\.[a-z]{2,3})+|mastodon(\.[a-z]+)+|"
            r"lemmy(\.[a-z]+)+|zalo\.me|line\.me|kakaotalk\.com|wechat\.com)$|"
            # Android apps report their package name.
            r"^(com\.reddit\.frontpage|com\.facebook\.(katana|orca|lite)|"
            r"com\.instagram\.android|com\.twitter\.android|com\.whatsapp|"
            r"org\.telegram\.messenger|com\.discord|com\.linkedin\.android|"
            r"com\.zing\.zalo|jp\.naver\.line\.android|com\.kakao\.talk)$"
        ),
    ),
]
# Referrer groups that are a trip out and back rather than a way in.
ROUND_TRIPS = {"This site", "Back from sign-in"}
# GoatCounter replaces some referrers with a generated name ("Email", "Google").
NAMED_REFERRERS = {
    "Search engines": {
        "google",
        "bing",
        "duckduckgo",
        "yahoo",
        "yandex",
        "ecosia",
        "baidu",
        "qwant",
        "startpage",
        "brave",
        "kagi",
    },
    "Email": {"email", "gmail", "outlook", "thunderbird", "yahoo mail"},
    "Social & forums": {
        "reddit",
        "facebook",
        "twitter",
        "x",
        "linkedin",
        "hacker news",
        "instagram",
        "youtube",
        "mastodon",
        "telegram",
        "whatsapp",
        "discord",
        "bluesky",
        "tiktok",
        "zalo",
        "line",
        "kakaotalk",
    },
    "AI assistants": {"chatgpt", "perplexity", "claude", "gemini", "copilot"},
}


def referrer_host(ref: str) -> str:
    parsed = urlparse(ref if "://" in ref else f"//{ref}")
    host = (parsed.hostname or ref).lower()
    return host.removeprefix("www.")


def referrer_source(ref: str, scheme: str) -> tuple[str, str]:
    """(group, label) for a hit's referrer and GoatCounter's referrer scheme."""
    ref = (ref or "").strip()
    if not ref:
        return DIRECT, "(none)"
    host = referrer_host(ref)
    for group, rule in REFERRER_RULES:
        if rule.search(host):
            return group, host
    if "." not in host:
        for group, names in NAMED_REFERRERS.items():
            if host in names:
                return group, ref
    if scheme == "c":
        return "Campaigns", ref
    if scheme == "g":
        return "Email" if "mail" in host else "Other websites", ref
    if scheme == "o":
        return "Apps & other", ref
    return "Other websites", host


MOBILE_SYSTEMS = ("android", "ios", "ipados")

# The aggregate API names a screen-size group only by its id; these are the
# labels GoatCounter's dashboard gives them.
SIZE_GROUPS = {
    "phone": "Phones",
    "largephone": "Large phones, small tablets",
    "tablet": "Tablets and small laptops",
    "desktop": "Computer monitors",
    "desktophd": "Monitors larger than HD",
    "unknown": "Unknown",
}


def device_class(size: str, system: str) -> str:
    """Phone / Tablet / Desktop from count.js's "width,height,scale" and the OS.

    The shorter screen side, so a phone held sideways is still a phone. A
    desktop OS is a desktop whatever its size (iPadOS Safari reports macOS, so
    iPads mostly land here).
    """
    try:
        w, h = (float(v) for v in size.split(",")[:2])
    except ValueError:
        w = h = 0.0
    short = min(w, h)
    mobile_os = system.lower().startswith(MOBILE_SYSTEMS)
    if short <= 0:
        return "Mobile (size unknown)" if mobile_os else "Unknown"
    if mobile_os or not system:
        return "Phone" if short < 600 else "Tablet"
    return "Desktop / laptop"


def without_version(name: str) -> str:
    """ "Chrome 131" -> "Chrome", "Windows 10" -> "Windows", "iOS 17.1" -> "iOS"."""
    return re.sub(r"\s+[\d.]+$", "", name.strip()) or "Unknown"


COUNTRY_NAMES = {
    "US": "United States",
    "GB": "United Kingdom",
    "DE": "Germany",
    "AT": "Austria",
    "CH": "Switzerland",
    "FR": "France",
    "ES": "Spain",
    "IT": "Italy",
    "NL": "Netherlands",
    "BE": "Belgium",
    "PT": "Portugal",
    "IE": "Ireland",
    "DK": "Denmark",
    "SE": "Sweden",
    "NO": "Norway",
    "FI": "Finland",
    "PL": "Poland",
    "CZ": "Czechia",
    "UA": "Ukraine",
    "TR": "Turkey",
    "RU": "Russia",
    "CA": "Canada",
    "MX": "Mexico",
    "BR": "Brazil",
    "AR": "Argentina",
    "CO": "Colombia",
    "CL": "Chile",
    "PE": "Peru",
    "IN": "India",
    "NP": "Nepal",
    "CN": "China",
    "JP": "Japan",
    "KR": "South Korea",
    "TW": "Taiwan",
    "HK": "Hong Kong",
    "SG": "Singapore",
    "AU": "Australia",
    "NZ": "New Zealand",
    "PH": "Philippines",
    "ID": "Indonesia",
    "VN": "Vietnam",
    "TH": "Thailand",
    "MY": "Malaysia",
    "PK": "Pakistan",
    "BD": "Bangladesh",
    "EG": "Egypt",
    "SA": "Saudi Arabia",
    "AE": "United Arab Emirates",
    "MA": "Morocco",
    "NG": "Nigeria",
    "ZA": "South Africa",
    "KE": "Kenya",
    "IL": "Israel",
    "GR": "Greece",
    "RO": "Romania",
    "HU": "Hungary",
}


def country_label(location: str) -> str:
    code = location.split("-")[0].strip().upper()
    if not code:
        return "Unknown"
    return COUNTRY_NAMES.get(code, code)


# ---------------------------------------------------------------------------
# GoatCounter API
# ---------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(
        self, status: int | None, message: str, retry_after: float | None = None
    ):
        super().__init__(message)
        self.status = status
        # Seconds until a rate limit resets, when GoatCounter said so.
        self.retry_after = retry_after


def _error_text(payload: bytes) -> str:
    try:
        body = json.loads(payload)
    except ValueError:
        return payload.decode("utf-8", "replace").strip()[:300] or "(empty response)"
    if isinstance(body, dict):
        if body.get("error"):
            return str(body["error"])
        if body.get("errors"):
            return json.dumps(body["errors"])
    return str(body)[:300]


def _wait_in_text(text: str) -> float | None:
    """Seconds from a Go duration in an error ("try again in 59m20.15s")."""
    match = re.search(r"\bin (\d[\d.hms]*)", text)
    if not match:
        return None
    parts = re.findall(r"(\d+(?:\.\d+)?)([hms])", match.group(1))
    return sum(float(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in parts) or None


class GoatCounter:
    def __init__(self, base_url: str, key: str):
        self.base_url = base_url.rstrip("/")
        self.key = key
        self._last_call = 0.0

    def call(
        self, method: str, path: str, *, params=None, body=None
    ) -> tuple[int, bytes]:
        url = self.base_url + path
        if params:
            url += "?" + urlencode(params, doseq=True)
        data = None if body is None else json.dumps(body).encode()
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "User-Agent": "goatcounter-report-script",
        }
        for attempt in range(6):
            wait = API_MIN_INTERVAL_S - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            request = Request(url, data=data, method=method, headers=headers)
            try:
                with urlopen(request, timeout=120) as response:
                    return response.status, response.read()
            except HTTPError as exc:
                payload = exc.read()
                reset = exc.headers.get("X-Rate-Limit-Reset", "")
                retry_in = float(reset) if reset.replace(".", "", 1).isdigit() else 1.0
                # A short reset is the per-second limit; a long one is the
                # hourly export limit, which isn't worth sleeping through.
                if exc.code == 429 and attempt < 5 and retry_in <= 10:
                    time.sleep(max(retry_in, 0.5))
                    continue
                text = _error_text(payload)
                raise ApiError(
                    exc.code,
                    text,
                    (retry_in if reset else _wait_in_text(text))
                    if exc.code == 429
                    else None,
                ) from None
            except URLError as exc:
                raise ApiError(
                    None, f"couldn't reach {self.base_url}: {exc.reason}"
                ) from None
        raise ApiError(429, "rate limited")

    def json(self, method: str, path: str, **kwargs) -> tuple[int, dict]:
        status, payload = self.call(method, path, **kwargs)
        try:
            return status, json.loads(payload or b"{}")
        except ValueError:
            raise ApiError(status, f"{path} didn't return JSON") from None


# ---------------------------------------------------------------------------
# The CSV export, cached and grown incrementally
# ---------------------------------------------------------------------------


@dataclass
class ExportCache:
    directory: Path

    @property
    def csv_path(self) -> Path:
        return self.directory / "hits.csv"

    @property
    def state_path(self) -> Path:
        return self.directory / "state.json"

    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}

    def save_state(self, state: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        os.replace(tmp, self.state_path)

    def has_data(self) -> bool:
        return self.csv_path.exists() and self.csv_path.stat().st_size > 0

    def append(self, export_text: str) -> int:
        """Add an export's rows to the cache; returns the number of rows added."""
        new_rows = list(csv.reader(io.StringIO(export_text)))
        new_rows = [r for r in new_rows if r]
        if not new_rows:
            return 0
        header, rows = new_rows[0], new_rows[1:]
        existing = ""
        if self.has_data():
            existing = self.csv_path.read_text(encoding="utf-8")
            old_header = next(csv.reader(io.StringIO(existing)), None)
            if old_header and old_header != header:
                raise SystemExit(
                    f"The export's columns changed ({old_header[:3]}… → {header[:3]}…). "
                    f"Move {self.csv_path} aside and run again to start a fresh cache."
                )
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        if not existing:
            writer.writerow(header)
        writer.writerows(rows)
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self.csv_path.with_suffix(".tmp")
        tmp.write_text(existing + out.getvalue(), encoding="utf-8")
        os.replace(tmp, self.csv_path)
        return len(rows)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def sync_export(gc: GoatCounter, cache: ExportCache, log) -> str | None:
    """Fetch the hits GoatCounter has recorded since the last export.

    Returns why there is nothing to use (the hourly limit, or an empty
    export), as a sentence for the report's notes.
    """
    state = cache.state()
    # Every POST counts against GoatCounter's hourly limit, a failed one too,
    # and asking again while blocked seems to restart the hour. So no request
    # goes out until the later of an hour after the last attempt and whatever
    # reset GoatCounter last gave.
    allowed_at = None
    if state.get("last_export_at"):
        allowed_at = datetime.fromisoformat(state["last_export_at"]) + EXPORT_COOLDOWN
    if state.get("export_blocked_until"):
        blocked = datetime.fromisoformat(state["export_blocked_until"])
        allowed_at = max(allowed_at, blocked) if allowed_at else blocked
    if allowed_at and _utcnow() < allowed_at:
        minutes = int((allowed_at - _utcnow()).total_seconds() // 60) + 1
        wait = (
            f"GoatCounter allows one export an hour "
            f"(next in ~{minutes} min, at {allowed_at.astimezone():%H:%M})"
        )
        if cache.has_data():
            log(f"Using the cached export: {wait}.")
        return f"No CSV export yet: {wait}"

    # GoatCounter added a JSON export in 2026; the CSV one now has to be asked
    # for by name.
    body = {"format": "csv"}
    if state.get("last_hit_id"):
        body["start_from_hit_id"] = int(state["last_hit_id"])
    log(
        "Starting a GoatCounter export"
        + (
            f" from hit #{body['start_from_hit_id']:,}…"
            if "start_from_hit_id" in body
            else " of all hits…"
        )
    )
    state["last_export_at"] = _utcnow().isoformat()
    state.pop("export_blocked_until", None)
    cache.save_state(state)
    try:
        _, export = gc.json("POST", "/export", body=body)
    except ApiError as exc:
        if exc.status == 429 and exc.retry_after:
            until = _utcnow() + timedelta(seconds=exc.retry_after)
            state["export_blocked_until"] = until.isoformat()
            cache.save_state(state)
        raise
    export_id = export.get("id")
    if export_id is None:
        raise ApiError(None, f"the export response had no id: {export}")

    deadline = time.monotonic() + EXPORT_TIMEOUT_S
    while not export.get("finished_at"):
        if export.get("error"):
            break
        if time.monotonic() > deadline:
            raise ApiError(
                None, f"export {export_id} didn't finish in {EXPORT_TIMEOUT_S}s"
            )
        time.sleep(2)
        _, export = gc.json("GET", f"/export/{export_id}")
    if export.get("error"):
        raise ApiError(None, f"export failed: {export['error']}")

    added = 0
    if int(export.get("num_rows") or 0) > 0:
        for _ in range(30):
            status, payload = gc.call("GET", f"/export/{export_id}/download")
            if status != 202:
                break
            time.sleep(2)
        else:
            raise ApiError(202, f"export {export_id} never became downloadable")
        if payload[:2] == b"\x1f\x8b":
            payload = gzip.decompress(payload)
        added = cache.append(payload.decode("utf-8-sig"))
    last_hit = int(export.get("last_hit_id") or 0)
    if last_hit > int(state.get("last_hit_id") or 0):
        state["last_hit_id"] = last_hit
    state["synced_at"] = _utcnow().isoformat()
    cache.save_state(state)
    log(f"Export {export_id}: {added:,} new hits.")
    if not cache.has_data():
        # The export reads GoatCounter's stored pageviews, which it keeps only
        # with this setting on (off by default); the totals don't need them.
        return (
            "GoatCounter's export is empty: the site isn't storing individual "
            "pageviews. Turn on Settings → Data collection → Individual "
            "pageviews; exports include pageviews from then on"
        )
    return None


# ---------------------------------------------------------------------------
# Hits and sessions
# ---------------------------------------------------------------------------


@dataclass
class Hit:
    path: str
    page: Page
    when: datetime  # in the report's time zone
    session: str
    referrer: str
    ref_scheme: str
    browser: str
    system: str
    size: str
    location: str


def _truthy(value: str) -> bool:
    return value.strip().lower() in ("true", "t", "1", "yes")


def _parse_when(value: str) -> datetime:
    when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def read_hits(path: Path, languages: dict[str, str], tz) -> tuple[list[Hit], Counter]:
    """Every pageview in the cached export, plus a count of what was skipped."""
    skipped: Counter[str] = Counter()
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            return [], skipped
        version = re.match(r"\d*", header[0]).group()
        drop_first = False
        if header[0].isdigit():  # "2,Path,…" rather than "2Path,…"
            header, drop_first = header[1:], True
        else:
            header = [header[0][len(version) :], *header[1:]]
        if version != EXPORT_VERSION:
            raise SystemExit(
                f"{path} is export format {version or '?'}; this script reads "
                f"version {EXPORT_VERSION}. Move it aside to start a fresh cache."
            )
        missing = [c for c in REQUIRED_COLUMNS if c not in header]
        if missing:
            raise SystemExit(f"{path} lacks the columns {missing}; header is {header}")
        col = {name: header.index(name) for name in REQUIRED_COLUMNS}

        hits = []
        for row in reader:
            if not row:
                continue
            if drop_first:
                row = row[1:]
            if len(row) < len(header):
                skipped["malformed rows"] += 1
                continue
            if row[col["Bot"]].strip() not in ("", "0"):
                skipped["bots"] += 1
                continue
            if _truthy(row[col["Event"]]):
                skipped["events"] += 1
                continue
            try:
                when = _parse_when(row[col["Date"]]).astimezone(tz)
            except ValueError:
                skipped["malformed rows"] += 1
                continue
            path_value = row[col["Path"]] or "/"
            hits.append(
                Hit(
                    path=path_value,
                    page=classify(path_value, languages),
                    when=when,
                    session=row[col["Session"]].strip(),
                    referrer=row[col["Referrer"]],
                    ref_scheme=row[col["Referrer scheme"]].strip(),
                    browser=row[col["Browser"]],
                    system=row[col["System"]],
                    size=row[col["Screen size"]],
                    location=row[col["Location"]],
                )
            )
    hits.sort(key=lambda h: h.when)
    return hits, skipped


@dataclass
class Session:
    id: str
    hits: list[Hit]

    @property
    def entry(self) -> Hit:
        return self.hits[0]

    @property
    def sections(self) -> set[str]:
        return {h.page.section for h in self.hits}

    @property
    def languages(self) -> set[str]:
        return {h.page.lang for h in self.hits if h.page.lang}

    def steps(self) -> list[str]:
        """Sections in visiting order, repeats in a row collapsed."""
        out: list[str] = []
        for hit in self.hits:
            if not out or out[-1] != hit.page.section:
                out.append(hit.page.section)
        return out


def build_sessions(hits: list[Hit]) -> list[Session]:
    grouped: dict[str, list[Hit]] = defaultdict(list)
    for i, hit in enumerate(hits):
        # A hit without a session ID can't be joined to anything: its own visit.
        grouped[hit.session or f"_nosession_{i}"].append(hit)
    sessions = [
        Session(sid, sorted(hs, key=lambda h: h.when)) for sid, hs in grouped.items()
    ]
    sessions.sort(key=lambda s: s.entry.when)
    return sessions


# ---------------------------------------------------------------------------
# What a visit did: quiz types, journeys
# ---------------------------------------------------------------------------


def quiz_type(page: Page) -> str | None:
    """The kind of quiz a question page belongs to; None for any other page."""
    if page.section == "number_drill":
        return f"Numbers · {page.mode}"
    return QUIZ_TYPE_OF_SECTION.get(page.section)


def quiz_types_of(session: Session) -> tuple[set[str], set[str]]:
    """(quiz types reached, quiz types finished) in one session.

    A results page finishes the kind of quiz whose question page came last
    before it. A friend challenge ends on its own page instead, so its rounds
    count as reached and never as finished.
    """
    reached: set[str] = set()
    finished: set[str] = set()
    last = None
    for hit in session.hits:
        kind = quiz_type(hit.page)
        if kind:
            reached.add(kind)
            last = kind
        elif hit.page.section in FINISHED_SECTIONS and last:
            finished.add(last)
    return reached, finished


FUNNEL_STAGES = (
    ("All sessions", lambda s: True),
    ("Viewed any language's pages", lambda s: bool(s.languages)),
    ("Opened number practice", lambda s: bool(s.sections & NUMBER_PRACTICE_SECTIONS)),
    (
        "Reached a drill question page",
        lambda s: bool(s.sections & NUMBER_DRILL_SECTIONS),
    ),
    ("Finished a drill (results page)", lambda s: "drill_results" in s.sections),
)
DEPTH_BANDS = (
    ("1 page", 1, 1),
    ("2", 2, 2),
    ("3", 3, 3),
    ("4-5", 4, 5),
    ("6-10", 6, 10),
    ("11-20", 11, 20),
    ("21+", 21, 10**9),
)
LEFT_THE_SITE = "Left the site"


def depth_band(pages: int) -> str:
    return next(label for label, lo, hi in DEPTH_BANDS if lo <= pages <= hi)


def journey(session: Session, max_steps: int = 5) -> str:
    """The sections in the order visited, repeats in a row collapsed."""
    steps = [section_label(k) for k in session.steps()]
    return " → ".join(steps[:max_steps]) + (" → …" if len(steps) > max_steps else "")


def language_name(code: str) -> str:
    return LANGUAGES.get(code, code)


def ui_language_name(code: str) -> str:
    return UI_LANGUAGE_NAMES.get(code) or LANGUAGES.get(code) or code


# ---------------------------------------------------------------------------
# Per-day counts: what the report's charts add up over the chosen days
# ---------------------------------------------------------------------------


class DayCounts:
    """dim -> label -> day -> count.

    The page sums a chart's dim over whichever days the reader picks, so
    everything a chart shows is counted per day here: sessions on the day they
    started, aggregate visits on the day GoatCounter counted them. A label in
    two parts ("Spanish\\tNumbers") is a row and its segment in a stacked chart.
    """

    def __init__(self, first: date):
        self.first = first
        self.dims: dict[str, dict[str, Counter]] = defaultdict(
            lambda: defaultdict(Counter)
        )

    def add(self, dim: str, label: str, day: date, n: int = 1) -> None:
        if n:
            self.dims[dim][label][(day - self.first).days] += n

    def sum(
        self, dim: str, start: date | None = None, end: date | None = None
    ) -> Counter:
        """Each label's count over [start, end], both included (default all)."""
        lo = (start - self.first).days if start else -(10**9)
        hi = (end - self.first).days if end else 10**9
        out: Counter[str] = Counter()
        for label, days in self.dims.get(dim, {}).items():
            out[label] = sum(n for i, n in days.items() if lo <= i <= hi)
        return +out

    def to_json(self) -> dict:
        # Each label's days as a flat [day index, count, day index, count, …].
        return {
            dim: {
                label: [x for i in sorted(days) for x in (i, days[i])]
                for label, days in labels.items()
            }
            for dim, labels in self.dims.items()
        }


@dataclass
class ReportData:
    source: str  # "export" | "api"
    unit: str  # what the counts count: "sessions" | "visits"
    first: date
    last: date
    tz_name: str
    totals: list[int]  # sessions or visits per day, first..last
    pageviews: list[int] | None  # page loads per day (export only)
    counts: DayCounts
    paths: dict[str, str]  # path -> its section, for the All pages table
    ui_since: date | None  # the first day every page said its UI language
    notes: list[str] = field(default_factory=list)
    # API: days with visits whose referrers, countries and devices weren't read
    # (a rate limit stopped the run); their charts say so.
    unread_days: list[date] = field(default_factory=list)
    # API: days whose countries per language practised weren't all read.
    unread_language_days: list[date] = field(default_factory=list)
    limit_lifts: datetime | None = None  # when the API may be asked again

    @property
    def total(self) -> int:
        return sum(self.totals)

    def day(self, i: int) -> date:
        return self.first + timedelta(i)


def _first_ui_language_day(pairs) -> date | None:
    """The first day a page that never has ?hl= in its real address was counted
    with one: from then on, every page says the language it was shown in."""
    return min(
        (
            day
            for page, day in pairs
            if page.hl and page.section in UNLOCALIZED_SECTIONS
        ),
        default=None,
    )


def data_from_sessions(
    sessions: list[Session], today: date, tz_name: str, notes: list[str]
) -> ReportData:
    """Everything the report shows, per day, from the hit-level export."""
    hits = [h for s in sessions for h in s.hits]
    first = min((h.when.date() for h in hits), default=today)
    last = max([today, *(h.when.date() for h in hits)])
    days = (last - first).days + 1
    totals, pageviews = [0] * days, [0] * days
    c = DayCounts(first)
    paths: dict[str, str] = {}
    ui_since = _first_ui_language_day((h.page, h.when.date()) for h in hits)

    for s in sessions:
        e = s.entry
        day = e.when.date()

        def add(dim: str, label: str) -> None:
            c.add(dim, label, day)

        totals[(day - first).days] += 1
        for h in s.hits:
            pageviews[(h.when.date() - first).days] += 1
            c.add("pageviews", h.path, h.when.date())
            paths.setdefault(h.path, section_label(h.page.section))
        for path in {h.path for h in s.hits}:
            add("views", path)

        group, label = referrer_source(e.referrer, e.ref_scheme)
        add("sources", group)
        if group not in (DIRECT, "This site"):
            add("referrers", label)
        country = country_label(e.location)
        device = device_class(e.size, e.system)
        add("countries", country)
        add("devices", device)
        # A session counts once, in the language most of its pages were shown in.
        shown_in = Counter(h.page.hl for h in s.hits if h.page.hl)
        top_ui = shown_in.most_common(1)[0][0] if shown_in else None
        exact_ui = ui_since is not None and day >= ui_since
        add("browsers", without_version(e.browser))
        add("systems", without_version(e.system))
        add("landing", section_label(e.page.section))
        add("landing_paths", e.path)
        add("heat", f"{e.when.weekday()},{e.when.hour}")
        add("depth", depth_band(len(s.hits)))
        add("journeys", journey(s))
        steps = s.steps()
        then = section_label(steps[1]) if len(steps) > 1 else LEFT_THE_SITE
        add("next", f"{section_label(steps[0])}\t{then}")

        for section in s.sections:
            add("sections", section_label(section))
        for stage, test in FUNNEL_STAGES:
            if test(s):
                add("funnel", stage)
        for feature, sections in FEATURES:
            if s.sections & sections:
                add("features", feature)
        if any(
            referrer_source(h.referrer, h.ref_scheme)[0] == "Back from sign-in"
            for h in s.hits
        ):
            add("features", SIGNED_IN)
        reached, finished = quiz_types_of(s)
        for kind in reached:
            add(
                "quiz_outcome",
                f"{kind}\t{'Finished' if kind in finished else 'Not finished'}",
            )
            add("device_quiz", f"{kind}\t{device}")

        by_language: dict[str, set[str]] = defaultdict(set)
        for h in s.hits:
            if h.page.lang:
                by_language[h.page.lang].add(h.page.section)
        for code, sections in by_language.items():
            name = language_name(code)
            add("lang_visited", name)
            kinds = {PRACTICE_KINDS[sec] for sec in sections if sec in PRACTICE_KINDS}
            if kinds:
                add("lang_practised", name)
                add("country_lang", f"{country}\t{name}")
                add("source_lang", f"{group}\t{name}")
                if exact_ui:
                    add("ui_lang", f"{ui_language_name(top_ui or 'en')}\t{name}")
            for kind in kinds:
                add("lang_kind", f"{name}\t{kind}")
            if sections & FINISHED_SECTIONS:
                add("lang_finished", name)

        add("ui_assumed", ui_language_name(top_ui) if top_ui else ASSUMED_ENGLISH)
        if exact_ui:
            add("ui", ui_language_name(top_ui or "en"))
            if group == "Search engines":
                add("search_ui", ui_language_name(e.page.hl or "en"))

    no_session = sum(1 for s in sessions if s.id.startswith("_nosession_"))
    if sessions and no_session / len(sessions) > 0.2:
        notes.append(
            f"{no_session:,} hits carry no session ID (GoatCounter's session "
            "tracking may be off), so each counts as its own visit and journeys "
            "are shorter than they really are."
        )
    return ReportData(
        source="export",
        unit="sessions",
        first=first,
        last=last,
        tz_name=tz_name,
        totals=totals,
        pageviews=pageviews,
        counts=c,
        paths=paths,
        ui_since=ui_since,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# The aggregate API, day by day
# ---------------------------------------------------------------------------

# Breakdowns GoatCounter only gives for a whole window, so they are asked for
# one day at a time: stat page -> how to read a row.
API_DAY_PAGES = ("toprefs", "locations", "browsers", "systems", "sizes")
# And countries again for each language practised that day, from its question
# pages only: language code -> rows, under this key of the day's breakdowns.
PRACTICE_LOCATIONS = "practice_locations"
# 2: a day's breakdowns are asked for with _api_day(); version 1's window took
# in the next day too, so every count it cached was two days'.
API_CACHE_VERSION = 2


@dataclass
class ApiCache:
    """The aggregate API's answers, kept between runs.

    The per-day breakdowns cost a request per breakdown per day, so a day is
    asked for once it's over and then kept; the last two days are asked for
    again, since one of them is still going on (in UTC, GoatCounter's day).
    The totals and per-path counts come in a few requests for every day at
    once, so they are refreshed on every run and kept only for --offline.
    """

    directory: Path

    @property
    def path(self) -> Path:
        return self.directory / "api.json"

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return data if data.get("version") == API_CACHE_VERSION else {}

    def save(self, data: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**data, "version": API_CACHE_VERSION}))
        os.replace(tmp, self.path)

    def has_data(self) -> bool:
        return bool(self.load().get("totals"))


def _api_window(start: date, end: date) -> dict:
    # GoatCounter wants hour-rounded RFC 3339 times. For the totals and the
    # per-page counts over every day at once; a day of breakdowns is _api_day.
    return {
        "start": f"{start.isoformat()}T00:00:00Z",
        "end": f"{(end + timedelta(1)).isoformat()}T00:00:00Z",
    }


def _api_day(day: date) -> dict:
    """One day's breakdowns: noon to noon, UTC.

    GoatCounter keeps the breakdowns per day and turns a window into dates in
    the time zone set in its settings, end included: a window ending at the
    next midnight UTC (or at 23:59 UTC, east of UTC) took in the whole next
    day too, so every day counted twice. Noon UTC is the same date in every
    time zone from UTC-11 to UTC+11.
    """
    noon = f"{day.isoformat()}T12:00:00Z"
    return {"start": noon, "end": noon}


def _api_stat_page(
    gc: GoatCounter, page: str, window: dict, paths: list[int] | None = None
) -> list[dict]:
    """A breakdown over a window, of every page or only of these path IDs."""
    out, offset = [], 0
    while True:
        params = {**window, "limit": 100, "offset": offset}
        if paths:
            params["include_paths"] = _id_list(paths)
        _, body = gc.json("GET", f"/stats/{page}", params=params)
        batch = body.get("stats") or []
        out.extend(batch)
        if not body.get("more") or not batch:
            return out
        offset += len(batch)


def _id_list(ids) -> str:
    # One comma-separated value: GoatCounter splits a list parameter on commas,
    # and a repeated one keeps only one of its values.
    return ",".join(str(i) for i in ids)


def _stat_rows(stats: list[dict]) -> list[list]:
    return [
        [
            s.get("id") or "",
            s.get("name") or "",
            s.get("ref_scheme") or "",
            int(s.get("count") or 0),
        ]
        for s in stats
    ]


def practice_languages_by_day(paths: dict[str, dict[str, int]]) -> dict[str, set]:
    """The languages whose question pages had visits, per day."""
    out: dict[str, set[str]] = defaultdict(set)
    for path, days in paths.items():
        page = classify(path, LANGUAGES)
        if page.lang and page.section in PRACTICE_KINDS:
            for day in days:
                out[day].add(page.lang)
    return out


def languages_to_split(day: str, by_day: dict[str, set]) -> set[str]:
    """The languages a UTC day's countries are asked for, one request each.

    GoatCounter's countries for a day and its per-page counts for that day
    needn't split the days at the same hour (some of its tables are kept per
    UTC day, and dates are read in the time zone set in its settings), so a
    visit early or late in the day can fall on the day before or after: each
    day is asked for the languages practised on its neighbours too. An empty
    answer costs a request, never a count.
    """
    d = date.fromisoformat(day)
    out: set[str] = set()
    for offset in (-1, 0, 1):
        out |= by_day.get((d + timedelta(offset)).isoformat(), set())
    return out


def _local_time(when: datetime) -> str:
    return when.astimezone().strftime("%H:%M")


def limit_lifts(raw: dict) -> datetime | None:
    """When GoatCounter's rate limit, met by an earlier run, lifts; None if it has."""
    try:
        when = datetime.fromisoformat(raw.get("retry_at") or "")
    except ValueError:
        return None
    return when if when > _utcnow() else None


def fetch_api(gc: GoatCounter, cache: ApiCache, today: date, log) -> dict:
    """Everything the API has, from the first day with a visit until today.

    GoatCounter limits more than the requests per second: a first run asks for
    every day there is, and can be told to wait for half an hour. When that
    lifts is kept with the cache, and until then no run asks again (asking is
    refused anyway); the per-day breakdowns read so far are kept too.
    """
    raw = cache.load()
    lifts = limit_lifts(raw)
    if lifts:
        raise ApiError(
            429,
            f"GoatCounter's rate limit lasts until {_local_time(lifts)}",
            (lifts - _utcnow()).total_seconds(),
        )
    try:
        return _fetch_api(gc, cache, raw, today, log)
    except ApiError as exc:
        if exc.status != 429 or not exc.retry_after:
            raise
        lifts = _utcnow() + timedelta(seconds=exc.retry_after)
        cache.save({**cache.load(), "retry_at": lifts.isoformat()})
        raise ApiError(
            429,
            f"GoatCounter's rate limit lasts until {_local_time(lifts)}",
            exc.retry_after,
        ) from None


def _fetch_api(gc: GoatCounter, cache: ApiCache, raw: dict, today: date, log) -> dict:
    days: dict[str, dict] = raw.get("days", {})

    log("Reading daily totals from the GoatCounter API…")
    window = _api_window(today - timedelta(API_DAYS_WHEN_ALL - 1), today)
    _, body = gc.json("GET", "/stats/total", params=window)
    totals: dict[str, int] = {}
    hourly: dict[str, list[int]] = {}
    for stat in body.get("stats") or []:
        day, n = (stat.get("day") or "")[:10], int(stat.get("daily") or 0)
        if day and n:
            totals[day] = n
            hourly[day] = [int(v or 0) for v in stat.get("hourly") or []]
    if not totals:
        return {"totals": {}, "hourly": {}, "paths": {}, "days": {}}
    first = date.fromisoformat(min(totals))

    log("Reading per-page counts…")
    window = _api_window(first, today)
    paths: dict[str, dict[str, int]] = defaultdict(dict)
    seen: list[int] = []
    # Each language's question pages, by ID: its countries are asked for by them.
    practice_ids: dict[str, list[int]] = defaultdict(list)
    while True:
        params = {**window, "limit": 100, "daily": "true"}
        if seen:
            params["exclude_paths"] = _id_list(seen)
        _, body = gc.json("GET", "/stats/hits", params=params)
        fresh = [h for h in body.get("hits") or [] if h.get("path_id") not in seen]
        for hit in fresh:
            seen.append(hit.get("path_id"))
            if hit.get("event"):
                continue
            path = hit.get("path") or "/"
            page = classify(path, LANGUAGES)
            if page.lang and page.section in PRACTICE_KINDS and hit.get("path_id"):
                practice_ids[page.lang].append(hit["path_id"])
            for stat in hit.get("stats") or []:
                n = int(stat.get("daily") or 0)
                if n:
                    paths[path][stat["day"][:10]] = n
        if not body.get("more") or not fresh:
            break

    # What each day still needs: a finished day is read once, the last two
    # again (one of them is still going on). Countries per language are asked
    # for apart, so a day read before a language's question pages had any
    # visit nearby (or before this report split them) asks only for those.
    recent = (today - timedelta(1)).isoformat()
    by_day = practice_languages_by_day(paths)
    plan: dict[str, tuple[bool, list[str]]] = {}
    for day in totals:
        whole = day not in days or day >= recent
        split = languages_to_split(day, by_day) & set(practice_ids)
        if not whole:
            split -= set(days[day].get(PRACTICE_LOCATIONS, {}))
        if whole or split:
            plan[day] = (whole, sorted(split))
    # Newest first: if GoatCounter's rate limit stops the run, the days it has
    # are the ones a report is most often looked at for.
    wanted = sorted(plan, reverse=True)
    if wanted:
        whole_days = sum(1 for whole, _ in plan.values() if whole)
        pairs = sum(len(split) for _, split in plan.values())
        requests = whole_days * len(API_DAY_PAGES) + pairs
        log(
            f"Reading referrers, countries, browsers and devices for {whole_days} "
            f"day{'' if whole_days == 1 else 's'}, and countries per language "
            f"practised for {pairs} day-language pair{'' if pairs == 1 else 's'} "
            f"(about {math.ceil(requests * API_MIN_INTERVAL_S)}s)…"
        )
    raw = {"totals": totals, "hourly": hourly, "paths": paths, "days": days}
    done = 0
    try:
        for n, day in enumerate(wanted, 1):
            whole, split = plan[day]
            window = _api_day(date.fromisoformat(day))
            entry = (
                {
                    page: _stat_rows(_api_stat_page(gc, page, window))
                    for page in API_DAY_PAGES
                }
                if whole
                else dict(days[day])
            )
            by_language = {} if whole else dict(entry.get(PRACTICE_LOCATIONS, {}))
            for code in split:
                by_language[code] = _stat_rows(
                    _api_stat_page(gc, "locations", window, practice_ids[code])
                )
            entry[PRACTICE_LOCATIONS] = by_language
            # Only a day read to the end is kept: a rate limit halfway leaves
            # it as it was, to be asked for again.
            days[day] = entry
            done += 1
            if n % 10 == 0:
                cache.save(raw)
    except ApiError as exc:
        # A first run asks for every day there is, a request per breakdown
        # per day, and GoatCounter limits more than the requests per second.
        # What was read is kept; the next run asks only for the rest.
        if exc.status != 429:
            raise
        left = len(wanted) - done
        wait = ""
        if exc.retry_after:
            lifts = _utcnow() + timedelta(seconds=exc.retry_after)
            raw["retry_at"] = lifts.isoformat()
            wait = f" after {_local_time(lifts)}"
        log(
            f"GoatCounter's rate limit stopped this run with {left} days still to "
            f"read; run again{wait} to read them. Reporting what it has."
        )
    finally:
        # Kept even when a request fails, so the next run carries on from here.
        cache.save(raw)
    return raw


def data_from_api(raw: dict, today: date, notes: list[str]) -> ReportData:
    """Everything the report shows, per day, from the aggregate API's counts."""
    totals_by_day = {date.fromisoformat(d): n for d, n in raw.get("totals", {}).items()}
    first = min(totals_by_day, default=today)
    last = max([today, *totals_by_day])
    totals = [
        totals_by_day.get(first + timedelta(i), 0)
        for i in range((last - first).days + 1)
    ]
    c = DayCounts(first)

    for day_s, hours in raw.get("hourly", {}).items():
        day = date.fromisoformat(day_s)
        for hour, n in enumerate(hours):
            c.add("heat", f"{day.weekday()},{hour}", day, n)

    pages = {path: classify(path, LANGUAGES) for path in raw.get("paths", {})}
    ui_since = _first_ui_language_day(
        (pages[path], date.fromisoformat(d))
        for path, days in raw.get("paths", {}).items()
        for d in days
    )
    paths: dict[str, str] = {}
    for path, days in raw.get("paths", {}).items():
        page = pages[path]
        section = section_label(page.section)
        paths[path] = section
        kind = quiz_type(page)
        practice = PRACTICE_KINDS.get(page.section)
        name = language_name(page.lang) if page.lang else None
        for day_s, n in days.items():
            day = date.fromisoformat(day_s)

            def add(dim: str, label: str) -> None:
                c.add(dim, label, day, n)

            add("views", path)
            add("sections", section)
            if name:
                add("lang_visited", name)
                if practice:
                    add("lang_practised", name)
                    add("lang_kind", f"{name}\t{practice}")
                    if ui_since and day >= ui_since:
                        ui = ui_language_name(page.hl or "en")
                        add("ui_lang", f"{ui}\t{name}")
                if page.section in FINISHED_SECTIONS:
                    add("lang_finished", name)
            if kind:
                add("quiz_reached", kind)
            for feature, sections in FEATURES:
                if page.section in sections:
                    add("features", feature)
            add(
                "ui_assumed",
                ui_language_name(page.hl) if page.hl else ASSUMED_ENGLISH,
            )
            if ui_since and day >= ui_since:
                add("ui", ui_language_name(page.hl or "en"))

    for day_s, breakdowns in raw.get("days", {}).items():
        day = date.fromisoformat(day_s)
        for _, name, scheme, n in breakdowns.get("toprefs", []):
            # Only referred visits: GoatCounter counts every page a visitor
            # opens and only the first carries a referrer, so "no referrer"
            # would lump direct arrivals in with every click inside the site.
            if not name.strip() or name.lower() in ("(no data)", "(unknown)"):
                continue
            group, label = referrer_source(name, scheme)
            c.add("sources", group, day, n)
            if group not in (DIRECT, "This site"):
                c.add("referrers", label, day, n)
            if group == "Back from sign-in":
                c.add("features", SIGNED_IN, day, n)
        for _, name, _, n in breakdowns.get("locations", []):
            c.add("countries", name or "Unknown", day, n)
        for code, rows in breakdowns.get(PRACTICE_LOCATIONS, {}).items():
            for _, name, _, n in rows:
                label = f"{name or 'Unknown'}\t{language_name(code)}"
                c.add("country_lang", label, day, n)
        for _, name, _, n in breakdowns.get("browsers", []):
            c.add("browsers", name or "Unknown", day, n)
        for _, name, _, n in breakdowns.get("systems", []):
            c.add("systems", name or "Unknown", day, n)
        for size_id, name, _, n in breakdowns.get("sizes", []):
            c.add("devices", SIZE_GROUPS.get(size_id, name or "Unknown"), day, n)

    unread = sorted(
        d for d in totals_by_day if d.isoformat() not in raw.get("days", {})
    )
    by_day = practice_languages_by_day(raw.get("paths", {}))
    unread_split = sorted(
        date.fromisoformat(d)
        for d in raw.get("totals", {})
        if languages_to_split(d, by_day)
        - set(raw.get("days", {}).get(d, {}).get(PRACTICE_LOCATIONS, {}))
    )
    lifts = limit_lifts(raw)
    if unread:
        notes.append(
            f"Referrers, countries, browsers and devices are still to be read for "
            f"{len(unread)} days ({unread[0]:%d %b %Y} – {unread[-1]:%d %b %Y}): "
            "GoatCounter's rate limit stopped the run. Run the report again"
            + (f" after {_local_time(lifts)}" if lifts else "")
            + " to read them."
        )
    split_only = sorted(set(unread_split) - set(unread))
    if split_only:
        notes.append(
            f"Countries per language practised are still to be read for "
            f"{len(split_only)} days ({split_only[0]:%d %b %Y} – "
            f"{split_only[-1]:%d %b %Y}). Run the report again"
            + (f" after {_local_time(lifts)}" if lifts else "")
            + " to read them."
        )
    notes.append(
        "From GoatCounter's aggregate API: counts are visits (GoatCounter's "
        "visitor count) on UTC days, and the session-based charts (landing pages, "
        "funnel, journeys, finishing a quiz) need the CSV export."
    )
    return ReportData(
        source="api",
        unit="visits",
        first=first,
        last=last,
        tz_name="UTC",
        totals=totals,
        pageviews=None,
        counts=c,
        paths=paths,
        ui_since=ui_since,
        notes=notes,
        unread_days=unread,
        unread_language_days=unread_split,
        limit_lifts=lifts,
    )


# ---------------------------------------------------------------------------
# The report: which charts, in which order
# ---------------------------------------------------------------------------


def chart(
    chart_id: str,
    title: str,
    kind: str,
    dim: str | None = None,
    *,
    sub: str = "",
    share: str | None = "sum",
    pie: bool = False,
    limit: int = 12,
    order: list[str] | None = None,
    wide: bool = False,
    **extra,
) -> dict:
    """One chart card, for the page's script to draw.

    kind: bars, stack (labels "row\\tsegment"), funnel, choose (labels
    "choice\\tlabel": bars for the choice picked in the card), ui (bars of
    the UI language, exact from the day the site began reporting it on every
    page, assumed English before; needs_ui_since: exact days only), matrix
    (labels "row\\tcolumn": one thing against another, as counts or as each
    row's or column's shares, row_noun and col_noun naming them; order and
    col_order fix an order), table, timeseries, heatmap. breakdown: counted
    from GoatCounter's per-day breakdowns, which an API run may not have read
    for every day yet ("language": its countries per language practised).
    share: what a bar's share is of ("sum": of this chart,
    whose parts make a whole and so can be a pie; "total": of all sessions or
    visits, where one can count in several bars; None: no share). note:
    "listening" adds the caveat about Listening's uncounted rounds.
    """
    return {
        "id": chart_id,
        "title": title,
        "kind": kind,
        "dim": dim,
        "sub": sub,
        "share": share,
        "pie": pie,
        "limit": limit,
        "order": order,
        "wide": wide,
        **extra,
    }


def report_sections(data: ReportData) -> list[dict]:
    exported = data.source == "export"
    u = data.unit
    kinds = list(dict.fromkeys(PRACTICE_KINDS.values()))
    sections = []

    sections.append(
        {
            "id": "languages",
            "number": 1,
            "title": "Which languages are practised?",
            "charts": [
                chart(
                    "lang-practised",
                    "Languages practised",
                    "bars",
                    "lang_practised",
                    pie=True,
                    limit=16,
                    sub="Sessions that reached a question in each language (number "
                    "drill, Listening or verb drill); one practising two counts in both."
                    if exported
                    else "Visits to each language's question pages (number drills, "
                    "Listening, verb drills).",
                ),
                chart(
                    "lang-kind",
                    "How each language is practised",
                    "stack",
                    "lang_kind",
                    limit=16,
                    row_header="Language",
                    segments=kinds,
                    extra_columns=[
                        {"header": "Finished", "dim": "lang_finished"},
                        {
                            "header": "Visited" if exported else "Page visits",
                            "dim": "lang_visited",
                        },
                    ],
                    sub=f"{u.capitalize()} per language and kind of practice. The table "
                    "adds finished (a results page) and visited (any of its pages, "
                    "Learn and number lists included)"
                    + ("." if exported else ", summed over its pages."),
                ),
            ],
        }
    )

    origin = [
        chart(
            "countries",
            "Countries",
            "bars",
            "countries",
            pie=True,
            breakdown=True,
            limit=15,
            sub=f"{u.capitalize()} by country, from the IP address (GoatCounter "
            "doesn't keep it).",
        ),
        chart(
            "sources",
            "Traffic sources",
            "bars",
            "sources",
            pie=True,
            breakdown=True,
            limit=10,
            sub="The referrer of each session's first page."
            if exported
            else "Visits that carried a referrer. Direct arrivals can't be told "
            "apart from clicks within the site here; the CSV export can.",
        ),
        chart(
            "referrers",
            "Top referrers",
            "bars",
            "referrers",
            limit=15,
            breakdown=True,
        ),
    ]
    if exported:
        origin += [
            chart(
                "landing",
                "Where sessions land",
                "bars",
                "landing",
                pie=True,
                sub="The part of the site each session's first page was in.",
            ),
            chart(
                "landing-paths", "Top landing pages", "bars", "landing_paths", limit=15
            ),
        ]
    sections.append(
        {
            "id": "origin",
            "number": 2,
            "title": "Where do users come from?",
            "charts": origin,
        }
    )

    ui = [
        chart(
            "ui",
            "Language the site is used in",
            "ui",
            pie=True,
            sub=(
                "Sessions by the language most of their pages were shown in."
                if exported
                else "Visits by the language each page was shown in."
            ),
        )
    ]
    if exported:
        ui.append(
            chart(
                "search-ui",
                "Arrived from a search engine, by language",
                "ui",
                "search_ui",
                pie=True,
                needs_ui_since=True,
                sub="Sessions whose first page came from a search engine, by the "
                "language it was shown in: whether the translated pages are found.",
            )
        )
    sections.append(
        {
            "id": "ui-language",
            "number": 3,
            "title": "What language do they use the site in?",
            "charts": ui,
        }
    )

    if exported:
        quizzes = [
            chart(
                "quizzes",
                "Quiz types",
                "stack",
                "quiz_outcome",
                pie=True,
                order=list(QUIZ_TYPES),
                sort=True,
                row_header="Quiz type",
                segments=["Finished", "Not finished"],
                ordinal=True,
                note="listening",
                sub="Sessions that reached a question page of each kind, and whether "
                "they reached its results page. A friend challenge's round counts as "
                "its kind and never as finished: it ends on the challenge's page.",
            ),
            chart(
                "funnel",
                "Number-drill funnel",
                "funnel",
                "funnel",
                share=None,
                order=[stage for stage, _ in FUNNEL_STAGES],
                sub="Sessions that got at least this far. A drill's results page "
                "comes after its tenth question.",
            ),
        ]
    else:
        quizzes = [
            chart(
                "quizzes",
                "Quiz types",
                "bars",
                "quiz_reached",
                pie=True,
                order=list(QUIZ_TYPES),
                sort=True,
                note="listening",
                sub="Visits to each kind's question pages. Whether they were finished "
                "needs the CSV export: a results page doesn't say which quiz it ends.",
            )
        ]
    sections.append(
        {
            "id": "quizzes",
            "number": 4,
            "title": "Which quiz types are popular?",
            "charts": quizzes,
        }
    )

    sections.append(
        {
            "id": "features",
            "number": 5,
            "title": "Which features are used?",
            "charts": [
                chart(
                    "features",
                    "Features used",
                    "bars",
                    "features",
                    share="total" if exported else None,
                    order=[f for f, _ in FEATURES] + [SIGNED_IN],
                    sort=True,
                    note="listening",
                    sub="Share of sessions that used each feature: a drill from its "
                    "first question, the verb list and index cards from opening them, "
                    "Signed in from coming back from the login. A session can use several."
                    if exported
                    else "Visits to each feature's pages, against all visits; Signed in "
                    "is visits referred by the login.",
                ),
                chart(
                    "sections",
                    "Every part of the site",
                    "bars",
                    "sections",
                    share="total" if exported else None,
                    limit=24,
                    sub="Share of sessions that opened each part of the site, setup "
                    "screens and results pages included."
                    if exported
                    else "Visits per part of the site, summed over its pages.",
                ),
            ],
        }
    )

    practised = (
        "sessions that reached a question in each language (one practising two "
        "counts in both)"
        if exported
        else "visits to each language's question pages, summed over its pages"
    )
    who = [
        chart(
            "country-lang",
            "Languages practised in each country",
            "matrix",
            "country_lang",
            share=None,
            limit=15,
            wide=True,
            breakdown=None if exported else "language",
            row_header="Country",
            row_noun="country",
            col_noun="language",
            sub=f"{practised.capitalize()}, by the country they came from. "
            "% of country: what each country practises; % of language: where "
            "each language's learners are.",
        ),
        chart(
            "ui-lang",
            "Languages practised, by the language the site is used in",
            "matrix",
            "ui_lang",
            share=None,
            wide=True,
            needs_ui_since=True,
            row_header="Site in",
            row_noun="site language",
            col_noun="language practised",
            sub=f"{practised.capitalize()}, by the language "
            + (
                "most of the session's pages were shown in."
                if exported
                else "the question page was shown in."
            ),
        ),
    ]
    if exported:
        who += [
            chart(
                "source-lang",
                "Languages practised, by traffic source",
                "matrix",
                "source_lang",
                share=None,
                wide=True,
                row_header="Source",
                row_noun="source",
                col_noun="language",
                sub=f"{practised.capitalize()}, by the referrer of the session's "
                "first page.",
            ),
            chart(
                "device-quiz",
                "Quiz types, by device",
                "matrix",
                "device_quiz",
                share=None,
                order=list(QUIZ_TYPES),
                col_order=[
                    "Phone",
                    "Tablet",
                    "Desktop / laptop",
                    "Mobile (size unknown)",
                    "Unknown",
                ],
                row_header="Quiz type",
                row_noun="quiz type",
                col_noun="device",
                note="listening",
                sub="Sessions that reached a question page of each kind, by "
                "device. % of device: what phone users pick against computer users.",
            ),
        ]
    sections.append(
        {
            "id": "who",
            "number": 6,
            "title": "Who practises what?",
            "charts": who,
        }
    )

    over_time = [
        chart(
            "daily",
            f"{u.capitalize()} per day",
            "timeseries",
            share=None,
            wide=True,
            sub=f"Days in {data.tz_name}."
            + (" Pageviews in the tooltip." if exported else ""),
        ),
        chart(
            "heat",
            "When " + ("sessions start" if exported else "visits happen"),
            "heatmap",
            "heat",
            share=None,
            wide=True,
            sub=f"Weekday × hour, {data.tz_name}. Visitors are worldwide, so this is "
            "the site's clock, not theirs.",
        ),
    ]
    sections.append({"id": "time", "title": "Over time", "charts": over_time})

    if exported:
        sections.append(
            {
                "id": "visits",
                "title": "Visits",
                "charts": [
                    chart(
                        "journeys",
                        "Most common journeys",
                        "bars",
                        "journeys",
                        share="total",
                        limit=15,
                        wide=True,
                        sub="Each session's sections in the order visited, repeats "
                        "collapsed, first five steps.",
                    ),
                    chart(
                        "depth",
                        "Pages per session",
                        "bars",
                        "depth",
                        pie=True,
                        order=[label for label, _, _ in DEPTH_BANDS],
                        sub="Page loads per session. Every answered drill question "
                        "reloads the page, so drilling sessions sit on the right.",
                    ),
                    chart(
                        "next",
                        "What sessions do after landing",
                        "choose",
                        "next",
                        pie=True,
                        choose_label="Landed on",
                        sub="The section each session went to after its first one.",
                    ),
                ],
            }
        )

    sections.append(
        {
            "id": "devices",
            "title": "Devices",
            "charts": [
                chart(
                    "devices",
                    "Devices",
                    "bars",
                    "devices",
                    pie=True,
                    breakdown=True,
                    sub="From screen size and OS."
                    if exported
                    else "GoatCounter's screen-size groups.",
                ),
                chart(
                    "browsers",
                    "Browsers",
                    "bars",
                    "browsers",
                    pie=True,
                    limit=8,
                    breakdown=True,
                ),
                chart(
                    "systems",
                    "Operating systems",
                    "bars",
                    "systems",
                    pie=True,
                    limit=8,
                    breakdown=True,
                ),
            ],
        }
    )

    columns = [{"header": "Visits", "dim": "views"}]
    if exported:
        columns.append({"header": "Pageviews", "dim": "pageviews"})
    sections.append(
        {
            "id": "pages",
            "title": "All pages",
            "charts": [
                chart(
                    "paths",
                    "Top paths",
                    "table",
                    share=None,
                    limit=60,
                    wide=True,
                    columns=columns,
                    sub="Visits = sessions that loaded the page (what GoatCounter's "
                    "dashboard counts); pageviews = every load."
                    if exported
                    else "Visits per path, as GoatCounter's dashboard counts them.",
                )
            ],
        }
    )
    return sections


TEMPLATE_PATH = Path(__file__).with_name("goatcounter_report.html")


def default_range(data: ReportData, days: int) -> tuple[date, date]:
    """The days the report opens on: the last `days` (0: all of them)."""
    if days <= 0:
        return data.first, data.last
    return max(data.first, data.last - timedelta(days - 1)), data.last


def render_report(data: ReportData, days: int, generated: datetime) -> str:
    start, end = default_range(data, days)
    notes = data.notes + [
        "GoatCounter doesn't see visitors whose ad blocker drops count.js, or "
        "anything after a page loaded (a Listening round's later questions swap "
        "in place). `flask quiz-stats` counts number drills on the server.",
        "count.js reports each page's canonical URL, so a shared preset link "
        "counts as its setup screen and every friend-challenge page as "
        "/challenge/link. A ?hl= on a counted path is the language the page was "
        "shown in.",
    ]
    if data.source == "export":
        notes.append(
            "A session is GoatCounter's session ID: one browser over a few hours. "
            "A person who comes back the next day is a new session, counted on "
            "the day it started."
        )
    source = (
        "GoatCounter CSV export (hit level)"
        if data.source == "export"
        else "GoatCounter stats API (aggregates)"
    )
    payload = {
        "source": data.source,
        "unit": data.unit,
        "tz": data.tz_name,
        "first": data.first.isoformat(),
        "last": data.last.isoformat(),
        "defaultFrom": start.isoformat(),
        "defaultTo": end.isoformat(),
        "uiSince": data.ui_since.isoformat() if data.ui_since else None,
        "unreadDays": [(d - data.first).days for d in data.unread_days],
        "unreadLanguageDays": [
            (d - data.first).days for d in data.unread_language_days
        ],
        "limitLifts": data.limit_lifts.isoformat() if data.limit_lifts else None,
        "totals": data.totals,
        "pageviews": data.pageviews,
        "dims": data.counts.to_json(),
        "paths": data.paths,
        "listening": [
            section_label("listening_setup"),
            section_label("listening_drill"),
        ],
        "sections": report_sections(data),
        "notes": notes,
        "footer": f"Source: {source}. Generated {generated:%d %b %Y %H:%M} UTC by "
        "tools/goatcounter_report.py.",
    }
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # Inside <script>: "</" would end the element, and U+2028/9 a JS line.
    blob = (
        blob.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return TEMPLATE_PATH.read_text(encoding="utf-8").replace("/*REPORT_DATA*/", blob)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

LANGUAGES: dict[str, str] = {}


def resolve_key() -> str | None:
    if os.environ.get("GOATCOUNTER_API_KEY"):
        return os.environ["GOATCOUNTER_API_KEY"]
    for name in (".env", ".env.prod"):
        value = dotenv_values(REPO_ROOT / name).get("GOATCOUNTER_API_KEY")
        if value:
            return value
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--site",
        default=os.environ.get("GOATCOUNTER_SITE", DEFAULT_SITE),
        help=f"GoatCounter site code (default {DEFAULT_SITE})",
    )
    parser.add_argument(
        "--api-url",
        help="API base URL, for a self-hosted GoatCounter "
        "(default https://<site>.goatcounter.com/api/v0)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=90,
        help="the range the report opens on: the last N days, 0 = everything "
        "(default 90). All data is fetched either way; pick any range in the page.",
    )
    parser.add_argument(
        "--source",
        choices=("auto", "export", "api"),
        default="auto",
        help="auto (default): the CSV export, else the aggregate API",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="don't call GoatCounter; use what the last run cached",
    )
    parser.add_argument(
        "--tz", default="UTC", help="time zone for days and hours (default UTC)"
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help=f"output directory (default {DEFAULT_OUT.relative_to(REPO_ROOT)})",
    )
    parser.add_argument(
        "--open", action="store_true", help="open the report in a browser"
    )
    args = parser.parse_args(argv)

    global LANGUAGES
    LANGUAGES = load_language_names()
    try:
        tz = ZoneInfo(args.tz)
    except (ZoneInfoNotFoundError, ValueError):
        parser.error(f"unknown time zone {args.tz!r}")

    def log(message: str) -> None:
        print(message, file=sys.stderr)

    cache = ExportCache(args.out / args.site)
    api_cache = ApiCache(args.out / args.site)
    notes: list[str] = []

    key = None if args.offline else resolve_key()
    if not args.offline and not key:
        if (cache.has_data() and args.source != "api") or api_cache.has_data():
            log("No GOATCOUNTER_API_KEY set: re-rendering what the last run cached.")
        else:
            parser.exit(
                2,
                "Set GOATCOUNTER_API_KEY (in .env or the environment). Create one in "
                f"GoatCounter: your name in the top menu → API, at "
                f"https://{args.site}.goatcounter.com.\n",
            )
    gc = (
        GoatCounter(args.api_url or f"https://{args.site}.goatcounter.com/api/v0", key)
        if key
        else None
    )

    data: ReportData | None = None
    if args.source in ("auto", "export"):
        if gc:
            try:
                reason = sync_export(gc, cache, log)
                if reason and not cache.has_data():
                    if args.source == "export":
                        parser.exit(1, f"{reason}.\n")
                    log(f"{reason}. Using the aggregate API meanwhile.")
                    notes.append(f"{reason}.")
            except ApiError as exc:
                if exc.status == 401:
                    parser.exit(2, f"GoatCounter rejected the API key (401): {exc}\n")
                hint = (
                    " The key may lack the export permission."
                    if exc.status == 403
                    else ""
                )
                if cache.has_data():
                    log(
                        f"Couldn't refresh the export ({exc}).{hint} Using the cached copy."
                    )
                    synced = cache.state().get("synced_at", "?")[:16].replace("T", " ")
                    notes.append(
                        f"The export couldn't be refreshed ({exc}); this is the "
                        f"cached copy from {synced} UTC."
                    )
                elif args.source == "export":
                    parser.exit(1, f"Export failed: {exc}.{hint}\n")
                else:
                    log(
                        f"Export failed ({exc}).{hint} Falling back to the aggregate API."
                    )
                    notes.append(f"The CSV export failed ({exc}).{hint}")
        if cache.has_data():
            hits, skipped = read_hits(cache.csv_path, LANGUAGES, tz)
            if skipped:
                notes.append(
                    "Left out: "
                    + ", ".join(f"{n:,} {what}" for what, n in skipped.items())
                    + "."
                )
            data = data_from_sessions(
                build_sessions(hits), datetime.now(tz).date(), args.tz, notes
            )
        elif args.source == "export":
            parser.exit(
                1,
                f"No cached export in {cache.directory}; run without --offline first.\n",
            )

    if data is None:
        today = datetime.now(timezone.utc).date()
        if gc:
            try:
                raw = fetch_api(gc, api_cache, today, log)
            except ApiError as exc:
                if exc.status == 401:
                    parser.exit(2, f"GoatCounter rejected the API key (401): {exc}\n")
                if not api_cache.has_data():
                    parser.exit(1, f"GoatCounter API error ({exc.status}): {exc}.\n")
                log(f"Couldn't refresh from the API ({exc}). Using the cached counts.")
                raw = api_cache.load()
                notes.append(f"Not refreshed ({exc}): the counts the last run cached.")
        elif api_cache.has_data():
            raw = api_cache.load()
            notes.append("Not refreshed: the aggregate counts the last run cached.")
        else:
            parser.exit(1, "No cached data and no API key.\n")
        data = data_from_api(raw, today, notes)

    args.out.mkdir(parents=True, exist_ok=True)
    report = args.out / "report.html"
    report.write_text(render_report(data, args.days, _utcnow()), encoding="utf-8")

    start, end = default_range(data, args.days)
    span = (data.last - data.first).days + 1
    print(
        f"\n  {data.total:,} {data.unit} from {data.first:%d %b %Y} to "
        f"{data.last:%d %b %Y} ({span:,} days), from the GoatCounter "
        + ("CSV export." if data.source == "export" else "stats API.")
    )
    print(
        f"  The report opens on {start:%d %b %Y} – {end:%d %b %Y}; pick any range "
        "at its top."
    )
    for note in data.notes:
        print(f"  ({note})")
    print(f"\nReport: {report}")
    if args.open:
        webbrowser.open(report.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
