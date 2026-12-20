"""Flask application for diminumero."""

import json
from collections import deque
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from urllib.parse import (
    parse_qsl,
    quote,
    quote_plus,
    urlencode,
    urlsplit,
    urlunsplit,
)

from flask import (
    Flask,
    Response,
    abort,
    g,
    has_request_context,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    jsonify,
)
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.flask_client import OAuth
from dotenv import load_dotenv
from flask_migrate import Migrate
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
import challenge
import click
import hashlib
import jinja2
import logging
import quiz_logic
import quiz_stats
import os
import random
import re
import secrets
import sys
import threading
import time
from pathlib import Path

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from models import (
    Card,
    ChallengeResult,
    ConjugationStat,
    DeckShare,
    PollResponse,
    VerbCard,
    db,
)
from config import (
    QUESTIONS_PER_QUIZ,
    CHALLENGE_MAX_SCORES,
    CHALLENGE_SCORE_DAYS,
    DEFAULT_UI_LANGUAGE,
    LOGIN_SESSION_DAYS,
    SITE_URL,
    SPEED_BONUS_TIME_EASY,
    SPEED_BONUS_TIME_ADVANCED,
    SPEED_BONUS_TIME_HARDCORE,
    SUPPORTED_UI_LANGUAGES,
    PARTIAL_UI_LANGUAGES,
    RTL_UI_LANGUAGES,
)
from languages import (
    AVAILABLE_LANGUAGES,
    get_default_number_system,
    get_feedback_expression,
    get_language_numbers,
    get_language_ui_name,
    get_languages_with_audio_mode,
    get_languages_with_conjugation,
    get_languages_with_conjugation_materials,
    get_languages_with_learn_materials,
    get_number_system,
    get_number_systems,
    get_number_usage_weights,
    get_ready_number_systems,
    is_language_ready,
    resolve_number_system,
)
from languages.listening import get_listening_numbers
from languages.notes_loader import get_notes
from languages.number_reference import (
    REFERENCE_RANGES,
    get_reference_numbers,
    get_reference_slugs,
    render_pattern,
)
from translations import TRANSLATIONS
from conjugation_config import (
    CONJ_QUESTIONS_DEFAULT,
    conj_card_scan_opt_in,
    conj_citation_form,
    conj_hint_model_verbs,
    conj_infinitive_particle,
    conj_optional_person_index,
    conj_persons,
    conj_tense_keys,
    conj_tenses,
    person_label,
    tense_hint,
    tense_hint_override,
    tense_label,
)
from languages.de import conjugations as de_conjugations
from languages.en import conjugations as en_conjugations
from languages.es import conjugations as es_conjugations
from languages.it import conjugations as it_conjugations

# Committed global verb pools, one per conjugation language. Every language
# with `has_conjugation: True` in languages/config.py must have an entry here.
CONJ_POOLS = {
    "es": es_conjugations.pool,
    "en": en_conjugations.pool,
    "it": it_conjugations.pool,
    "de": de_conjugations.pool,
}

# Fallback language for globally-rendered conjugation links (nav, home page)
# when the session's learn language has no conjugation section.
DEFAULT_CONJUGATION_LANG = "es"


def _conj_pool(lang_code: str):
    """The committed verb pool for a conjugation language."""
    return CONJ_POOLS[lang_code]


def _current_conjugation_lang() -> str:
    """Conjugation language for globally-rendered links (nav, home page).

    Follows the session's learn language when that language has a conjugation
    section, so e.g. a German learner's nav points at /de/conjugate.
    """
    learn_lang = session.get("learn_language")
    if learn_lang in get_languages_with_conjugation():
        return learn_lang
    return DEFAULT_CONJUGATION_LANG


# Load environment variables from .env file
load_dotenv()

app = Flask(__name__)
# Trust X-Forwarded-Proto/Host from the reverse proxy (Coolify/Traefik) so
# url_for(..., _external=True) emits https URLs — required for the Auth0
# redirect_uri to match the allowed callback in production.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = os.environ.get(
    "FLASK_SECRET_KEY", "dev-secret-key-change-in-production"
)

# Session cookie. A logged-in session is made permanent (see
# persist_login_session) so the login survives the browser being closed; the
# lifetime below is that cookie's Expires and also the age past which Flask
# rejects any session cookie's signature.
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=LOGIN_SESSION_DAYS),
    # Re-issue the cookie only when the session changes, as before. Refreshing
    # it on every request would put Set-Cookie on each static asset, and the
    # login is capped from its start anyway (expire_old_login).
    SESSION_REFRESH_EACH_REQUEST=False,
    SESSION_COOKIE_HTTPONLY=True,
    # Lax still sends the cookie on the top-level redirect back from Auth0, so
    # /callback can read its OAuth state; Strict would break logging in.
    SESSION_COOKIE_SAMESITE="Lax",
    # HTTPS-only in production. The dev server (`flask run --debug`) is plain
    # http, where a Secure cookie would be dropped by some browsers.
    SESSION_COOKIE_SECURE=not app.debug,
)

# SQLite lives under Flask's instance folder (gitignored, mount as a Docker
# volume in prod). The DATABASE_URL env var lets prod swap to Postgres later.
os.makedirs(app.instance_path, exist_ok=True)
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
    "DATABASE_URL",
    f"sqlite:///{os.path.join(app.instance_path, 'diminumero.db')}",
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
# pool_pre_ping issues a cheap SELECT 1 before handing out a pooled connection,
# so a dropped Postgres connection (host NAT/firewall idle timeout) is detected
# and replaced instead of raising on the next real query. pool_recycle forces
# connections younger than 280s, staying under typical 300s idle cutoffs.
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_recycle": 280,
}
db.init_app(app)
migrate = Migrate(app, db)
app.cli.add_command(quiz_stats.quiz_stats_command)


# Send app.logger output to stdout so `docker logs` captures it. Without this,
# uncaught exceptions disappear and 500s are impossible to diagnose.
if not app.logger.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    app.logger.addHandler(handler)
app.logger.setLevel(logging.INFO)


@app.errorhandler(Exception)
def handle_unhandled_exception(e):
    """Log every unhandled exception so 500s show up in container logs."""
    if isinstance(e, HTTPException):
        return e
    app.logger.exception("Unhandled exception on %s %s", request.method, request.path)
    return ("Internal Server Error", 500)


# Auth0 OIDC client (Authlib).
# AUTH0_DOMAIN, AUTH0_CLIENT_ID, AUTH0_CLIENT_SECRET must be set in the env;
# see .env.example. The /login, /callback, /logout, /cards routes depend on this.
oauth = OAuth(app)
_auth0_domain = os.environ.get("AUTH0_DOMAIN")
if _auth0_domain:
    oauth.register(
        name="auth0",
        client_id=os.environ.get("AUTH0_CLIENT_ID"),
        client_secret=os.environ.get("AUTH0_CLIENT_SECRET"),
        client_kwargs={"scope": "openid profile email"},
        server_metadata_url=(
            f"https://{_auth0_domain}/.well-known/openid-configuration"
        ),
    )


def login_required(view):
    """Redirect to /login when no Auth0 user is on the session."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user" not in session:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def _verb_challenge_running(lang_code: str | None = None) -> bool:
    """Whether the session's conjugation drill is a friend's verb challenge.

    With `lang_code`, only one started for that language counts, the same
    scoping _get_conjugate_state() applies.
    """
    state = session.get("conjugate_practice")
    if not state or not state.get("challenge"):
        return False
    return lang_code is None or state.get("lang", DEFAULT_CONJUGATION_LANG) == lang_code


def login_or_verb_challenge_required(view):
    """login_required, except while a friend's verb challenge is being played.

    A verb challenge runs on the conjugation drill's routes, and like every
    challenge it needs no account to play: the verbs come from its token, not
    from the player's list. Every other conjugation drill still needs a login.
    """

    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user" not in session and not _verb_challenge_running(
            kwargs.get("lang_code")
        ):
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


# ===== UI language in the URL =====
# The UI language lives in the session, and a crawler has no session, so a search
# engine could only ever see a page's English rendering. `?hl=de` gives each
# translation an address of its own. The English version keeps the plain URL,
# which every link already out there points at. Being in the URL, the language
# can't be cookie-dependent for a crawler, and being copied to the session, it
# stays with a person who lands from a search result and clicks on.

UI_LANGUAGE_PARAM = "hl"

# UI languages with their own URLs, default first. A partial locale is mostly
# English under another name, so it can be chosen but search engines aren't told
# about it. Dropping a code from PARTIAL_UI_LANGUAGES publishes it here too.
URL_UI_LANGUAGES = (
    DEFAULT_UI_LANGUAGE,
    *sorted(SUPPORTED_UI_LANGUAGES - PARTIAL_UI_LANGUAGES - {DEFAULT_UI_LANGUAGE}),
)

# The pages a search engine is pointed at. Quizzes, results and cards are bound
# to a session or a login and have no language versions to offer.
LOCALIZED_ENDPOINTS = frozenset(
    {
        "about",
        "conjugation_cheat_sheet",
        "imprint",
        "index",
        "learn",
        "learn_conjugations",
        "listen_modes",
        "mode_selection",
        "number_modes",
        "number_reference",
        "privacy",
        "worksheet",
    }
)

# A link passing any other value is a preset, a numeral-system choice or a printed
# sheet's address, none of which is simply "this page in that language".
_PAGE_URL_VALUES = frozenset({"lang_code", "range_slug"})


@lru_cache(maxsize=1)
def _template_names():
    return frozenset(app.jinja_env.list_templates())


def _page_versions(endpoint, lang_code=None):
    """The UI languages a page is really translated into, default first.

    Derived from what exists, so adding a template publishes its URL, and a page
    is never advertised in a language where only the buttons would change. Empty
    for a page search engines aren't pointed at.
    """
    if endpoint not in LOCALIZED_ENDPOINTS:
        return ()
    if endpoint in ("learn", "learn_conjugations"):
        # learn_es_de.html, learn_conjugations_es_de.html
        names = _template_names()
        return tuple(
            ui_lang
            for ui_lang in URL_UI_LANGUAGES
            if f"{endpoint}_{lang_code}_{ui_lang}.html" in names
        )
    if endpoint == "conjugation_cheat_sheet":
        # Tense names and explanations exist in English and in the language
        # itself. In any other UI language its tables would be headed in English.
        return tuple(
            ui_lang
            for ui_lang in URL_UI_LANGUAGES
            if ui_lang in (DEFAULT_UI_LANGUAGE, lang_code)
        )
    return URL_UI_LANGUAGES


def _localized_url(path, ui_lang):
    """The absolute address of a page's version in one UI language."""
    url = SITE_URL.rstrip("/") + path
    if ui_lang and ui_lang != DEFAULT_UI_LANGUAGE:
        url += f"?{UI_LANGUAGE_PARAM}={ui_lang}"
    return url


def _canonical_url():
    """This page's own address: its version in the URL's language, if it has one.

    Each language version has to name itself as canonical. One pointing at the
    English version tells a search engine to drop the translation.
    """
    url_language = g.get("url_ui_language")
    versions = _page_versions(
        request.endpoint, (request.view_args or {}).get("lang_code")
    )
    return _localized_url(
        request.path, url_language if url_language in versions else None
    )


@app.before_request
def initialize_ui_language():
    """Take the UI language from `?hl=` if the URL names one, else the session."""
    requested = request.args.get(UI_LANGUAGE_PARAM)
    g.url_ui_language = (
        requested
        if requested in URL_UI_LANGUAGES and requested != DEFAULT_UI_LANGUAGE
        else None
    )
    if requested in SUPPORTED_UI_LANGUAGES:
        # Only when it differs: an unchanged session sets no cookie, which is what
        # lets a returning visitor's response stay in a shared cache.
        if session.get("language") != requested:
            session["language"] = requested
    elif "language" not in session:
        session["language"] = DEFAULT_UI_LANGUAGE


@app.url_defaults
def keep_ui_language_in_links(endpoint, values):
    """Point a page at ?hl=de to the German versions of the pages it links to.

    A crawler keeps no session. Without this, every link on a German page would
    lead it to English, and the German pages would be reachable only through the
    sitemap. People don't depend on it: their language is in the session.
    """
    url_language = g.get("url_ui_language")
    if not url_language or UI_LANGUAGE_PARAM in values:
        return
    if not _PAGE_URL_VALUES.issuperset(values):
        return
    if url_language in _page_versions(endpoint, values.get("lang_code")):
        values[UI_LANGUAGE_PARAM] = url_language


@app.before_request
def expire_old_login():
    """End a login LOGIN_SESSION_DAYS after it happened, however active it is.

    The cookie is re-signed whenever the session changes, so without this cap
    a session in use — or a copy of its cookie — would never expire. The clock
    is the ID token's `iat`, which the user can't move because the session is
    signed. Authlib rejects an ID token without one, so every real login has
    it; only a test fixture's hand-made user lacks it.
    """
    issued_at = (session.get("user") or {}).get("iat")
    if not isinstance(issued_at, (int, float)):
        return
    if time.time() - issued_at > app.permanent_session_lifetime.total_seconds():
        session.pop("user", None)


@app.after_request
def persist_login_session(response):
    """Make the session cookie outlive the browser exactly while logged in.

    Flask's default session cookie has no Expires, so the browser deletes it
    when its session ends. On a laptop that is rare; on a phone it happens
    whenever the OS reclaims the backgrounded browser, and every time a
    home-screen app is closed — which users saw as being signed out at random.

    Settled here, after the view, rather than once at login: `permanent` is
    just a key in the session, so every `session.clear()` that carries the
    login over (starting a quiz, /restart) would otherwise drop it again.
    """
    logged_in = "user" in session
    if session.permanent != logged_in:
        session.permanent = logged_in
    return response


@app.url_defaults
def add_static_cache_bust(endpoint, values):
    """Append ?v=<file-mtime> to every static URL so an edited asset is fetched
    immediately while the file itself can still be cached for a long time.

    Costs one extra `stat` per asset — negligible, and the same stat Flask's
    static handler does to serve the file anyway.
    """
    if endpoint != "static" or not values.get("filename"):
        return
    try:
        mtime = os.stat(os.path.join(app.static_folder, values["filename"])).st_mtime
    except OSError:
        return
    values["v"] = str(int(mtime))


@app.after_request
def set_cache_headers(response):
    """Set Cache-Control headers based on the route."""
    path = request.path
    if g.get("no_store"):
        # A quiz rendered from a shared preset link lives on an otherwise
        # cacheable URL (/<lang>/numbers) but carries a live question and a
        # Set-Cookie — never let a proxy hand it to the next student.
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    if response.status_code >= 400:
        # The rules below describe a page, not its absence. A reference page is
        # a real 404 until its data is complete, and a proxy holding that 404
        # for an hour would hide the page for an hour after it ships.
        response.headers["Cache-Control"] = "no-store"
        return response
    if response.mimetype == "application/pdf":
        # A worksheet PDF is seed-addressed and deterministic, so this URL is
        # always this exact document — worth a CDN or browser holding on to.
        # Keyed off the mimetype, not the path, so an HTML fallback served
        # after a failed render is never marked immutable.
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path in ("/about", "/privacy", "/imprint", "/"):
        response.headers["Cache-Control"] = "public, max-age=3600"
    elif path in ("/sitemap.xml", "/robots.txt", "/favicon.ico"):
        response.headers["Cache-Control"] = "public, max-age=86400"
    elif (
        "/quiz/" in path
        or "/results" in path
        or path.startswith("/api/")
        or path in ("/login", "/callback", "/logout")
        or path.startswith("/cards")
        or "/conjugate" in path
        # Who is looking decides what a challenge page says ("you scored…").
        or path.startswith("/challenge")
    ):
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
    elif path.startswith("/static/"):
        # Versioned (?v=<mtime>) static URLs are safe to cache long-term: the
        # URL changes whenever the file does, so an edit is fetched immediately.
        # Unversioned direct hits keep the short, revalidating cache.
        if request.args.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=600"
    elif (
        "/learn" in path
        or "/numbers/" in path
        or path.endswith("/conjugation-cheat-sheet")
    ):
        response.headers["Cache-Control"] = "public, max-age=3600"
    else:
        response.headers["Cache-Control"] = "public, max-age=600"
    # A shared cache (a school's TLS-inspecting proxy, a CDN) must never store
    # a response that carries the session cookie or was rendered for a
    # logged-in user (the nav shows their name): it would hand that login to
    # whoever asks next. The browser's own cache may still keep it. Checking
    # "user" too, not only Set-Cookie, keeps this right whichever order the
    # after_request hooks run in: persist_login_session may add a Set-Cookie
    # after this, but only to a session that holds a user or has already
    # changed during this request.
    if "user" in session or app.session_interface.should_set_cookie(app, session):
        response.headers["Cache-Control"] = response.headers["Cache-Control"].replace(
            "public", "private"
        )
    return response


OG_LOCALE_MAP = {
    "en": "en_US",
    "de": "de_DE",
    "es": "es_ES",
    "it": "it_IT",
    "fr": "fr_FR",
    "pt": "pt_BR",
    "ar": "ar_SA",
    "uk": "uk_UA",
    "cy": "cy_GB",
}


# What a page is called in a breadcrumb, in the UI language.
BREADCRUMB_TEXT_KEYS = {
    "about": "footer_about",
    "imprint": "footer_imprint",
    "privacy": "footer_privacy",
    "learn": "learn_nav_button",
    "learn_conjugations": "learn_nav_conjugations_button",
    "listen_modes": "home_audio_mode_title",
    "number_modes": "menu_numbers_title",
    "worksheet": "worksheet_title",
}


@app.context_processor
def inject_seo_context():
    """Inject SEO-related variables into all templates."""
    ui_language = session.get("language", DEFAULT_UI_LANGUAGE)
    canonical_url = _canonical_url()
    url_language = g.get("url_ui_language")
    has_quiz_params = _has_preset_params()
    page_lang_code = (request.view_args or {}).get("lang_code")
    versions = _page_versions(request.endpoint, page_lang_code)

    # A drill started from a preset link is noindex, so it has no versions to
    # offer. Its switcher falls back to /set_language/, because a link to this
    # URL in another language would start the drill again; /set_language/
    # returns to the drill's own route instead (_language_switch_target).
    offered = () if has_quiz_params else versions
    hreflang_links = []
    if len(offered) > 1:
        hreflang_links = [
            {"code": code, "url": _localized_url(request.path, code)}
            for code in offered
        ]
        hreflang_links.append(
            {"code": "x-default", "url": _localized_url(request.path, None)}
        )
    # Plain links rather than /set_language/, which robots.txt blocks and which
    # relies on the Referer header to find its way back. Built from the path as
    # requested, not with url_for(): the query is whatever a visitor typed, and
    # passed to url_for() as keywords, "?lang_code=" or "?_method=" would be read
    # as a route argument or a build option and fail, and "?_external=1" would
    # make every link absolute.
    page_query = [
        (key, value)
        for key, value in request.args.items(multi=True)
        if key != UI_LANGUAGE_PARAM
    ]
    page_path = quote(request.script_root + request.path)
    ui_language_urls = {
        code: f"{page_path}?{urlencode([*page_query, (UI_LANGUAGE_PARAM, code)])}"
        for code in offered
    }

    # og:locale
    og_locale = OG_LOCALE_MAP.get(ui_language, "en_US")
    og_locale_alternates = [
        OG_LOCALE_MAP[code]
        for code in offered
        if code != ui_language and code in OG_LOCALE_MAP
    ]

    # Breadcrumbs
    breadcrumbs = [{"name": "diminumero", "url": _localized_url("/", url_language)}]
    path = request.path.strip("/")
    if path:
        parts = path.split("/")
        if parts[0] in AVAILABLE_LANGUAGES:
            lang_name = get_language_ui_name(parts[0], ui_language)
            breadcrumbs.append(
                {"name": lang_name, "url": _localized_url(f"/{parts[0]}", url_language)}
            )
            if len(parts) >= 2:
                sub = "/".join(parts[1:])
                # A page may name itself; the URL only makes a passable fallback.
                leaf = g.get("breadcrumb_leaf")
                if not leaf and request.endpoint in BREADCRUMB_TEXT_KEYS:
                    leaf = get_text(BREADCRUMB_TEXT_KEYS[request.endpoint])
                breadcrumbs.append(
                    {
                        "name": leaf or sub.replace("/", " - ").title(),
                        "url": canonical_url,
                    }
                )
        elif request.endpoint in BREADCRUMB_TEXT_KEYS:
            breadcrumbs.append(
                {
                    "name": get_text(BREADCRUMB_TEXT_KEYS[request.endpoint]),
                    "url": canonical_url,
                }
            )

    return {
        "ui_language": ui_language,
        "ui_dir": "rtl" if ui_language in RTL_UI_LANGUAGES else "ltr",
        # A locale that is still being translated is served with English
        # fallbacks; the page says so instead of pretending to be finished.
        "ui_language_partial": ui_language in PARTIAL_UI_LANGUAGES,
        "site_url": SITE_URL,
        "canonical_url": canonical_url,
        "hreflang_links": hreflang_links,
        "ui_language_urls": ui_language_urls,
        "og_locale": og_locale,
        "og_locale_alternates": og_locale_alternates,
        "breadcrumbs": breadcrumbs,
        "user": session.get("user"),
        "conjugation_lang": _current_conjugation_lang(),
        # Inline banner for a shared preset link whose params were adjusted.
        "preset_notices": g.get("preset_notices") or [],
        # Any URL carrying quiz params is a duplicate of the clean route as
        # far as a crawler is concerned: canonical_url above already drops the
        # query string, and base.html adds noindex when this is set.
        "has_quiz_params": has_quiz_params,
    }


def get_text(key, learn_language=None):
    """Get translated text for the current language.

    `learn_language` overrides the session's learn language for keys whose
    text names the practiced language (LANGUAGE_NAME_PLACEHOLDER) — used by
    pages with their own language in the URL, e.g. /<lang>/conjugate.
    """
    ui_language = session.get("language", DEFAULT_UI_LANGUAGE)
    if learn_language is None:
        learn_language = session.get("learn_language", "es")

    # Language name keys are resolved from languages/config.py
    if key.startswith("lang_") and key.endswith("_name"):
        lang_code = key[5:-5]
        return get_language_ui_name(lang_code, ui_language)

    lang_texts = TRANSLATIONS.get(ui_language, {})
    if key in lang_texts:
        text = lang_texts[key]
    else:
        # Fall back to English for keys not translated in this UI language
        # (e.g. newer features) rather than leaking the raw key to the page.
        text = TRANSLATIONS.get(DEFAULT_UI_LANGUAGE, {}).get(key, key)
    text = text.replace(
        "LANGUAGE_NAME_PLACEHOLDER",
        get_language_ui_name(learn_language, ui_language),
    )
    return text


def _conj_text(key: str, lang_code: str) -> str:
    """Translated text for a per-conjugation-language key.

    A few conjugation strings name the language being conjugated (page title,
    add-verb placeholder, "not in our … list" error); those exist as one
    ``<key>_<lang>`` variant per conjugation language and are looked up here.
    """
    return get_text(f"{key}_{lang_code}")


# ===== Numeral systems =====
# A language may have more than one way of saying its numbers — Welsh decimal
# vs traditional, and the same shape would fit Korean Sino vs native or
# Belgian French. The declaration lives in languages/config.py; everything
# here is about carrying one choice through a drill and never showing a
# control to the 14 languages that have nothing to choose between.


def _number_system_text_key(lang_code, system_key):
    """The i18n key suffix a system's UI strings live under.

    Defaults to the system key, so a language that doesn't care gets
    `number_system_name_<key>` for free. Welsh overrides it to name its systems
    in Welsh (Degol / Ugeiniol) without claiming the generic `decimal` key for
    every language that might declare one later.
    """
    system = get_number_system(lang_code, system_key) or {}
    return system.get("label_key", system_key)


def _number_system_label(lang_code, system_key):
    """Translated name of a numeral system ('Degol', 'Ugeiniol')."""
    key = f"number_system_name_{_number_system_text_key(lang_code, system_key)}"
    label = get_text(key, learn_language=lang_code)
    return system_key.capitalize() if label == key else label


def _number_system_desc(lang_code, system_key):
    """One-line 'what it's for' blurb, or '' when the system has none."""
    key = f"number_system_desc_{_number_system_text_key(lang_code, system_key)}"
    desc = get_text(key, learn_language=lang_code)
    return "" if desc == key else desc


def _session_number_system(lang_code, requested=None):
    """The numeral system in force, remembered for the rest of the session.

    Anything unusable — another language's system, a typo, a system whose deck
    is still incomplete — resolves back to the language's default instead of
    raising, the same way an unusable range in a shared link does.
    """
    if requested is None:
        requested = session.get("number_system")
    resolved = resolve_number_system(lang_code, requested)
    session["number_system"] = resolved
    return resolved


def _drill_number_system(lang_code):
    """The numeral system the running drill asks its questions in.

    The session's, except during a friend challenge, which runs on its own:
    the language's default, or the system a round sent after it was played
    was played in (it is the same round for everyone). Read from the round's
    entry, never written to `number_system`, so the person's own choice is
    never written over: there is nothing to put back however the challenge
    ends, finished, abandoned for another drill or replaced by a second one.
    """
    running = session.get("challenge")
    if running:
        return resolve_number_system(lang_code, running.get("system") or None)
    # Fixed when the drill starts (_seed_quiz_session()): `?system=` on the
    # config screen and the menu's pills change `number_system` without ending
    # a drill, which must not switch the questions still to come, nor what a
    # finished round is sent to a friend as (_finished_drill()).
    return resolve_number_system(
        lang_code, session.get("drill_system") or session.get("number_system")
    )


def _session_usage_weights(lang_code, deck):
    """How often each number of the running drill's `deck` is worth asking, or None.

    Declared by the deck itself (traditional Welsh is the only one so far), so
    every other language's number drills draw exactly as they did before. A
    Listening drill multiplies in its band balance (_listening_band_weights()),
    so the numbers recorded beyond the deck add variety, not larger numbers.
    """
    system = resolve_number_system(lang_code, _drill_number_system(lang_code))
    declared = get_number_usage_weights(lang_code, system)
    if session.get("mode") != "audio":
        return declared
    balance = _listening_band_weights(lang_code, system, deck)
    if not declared:
        return balance or None
    return {
        num: declared.get(num, 1.0) * balance.get(num, 1.0)
        for num in set(declared) | set(balance)
    }


def _listening_band_weights(lang_code, system, pool):
    """{number: multiplier} that gives a Listening draw from `pool` the deck's mix.

    Listening plays the deck plus the numbers recorded beyond it, many more of
    them three-digit and above. Balanced against the part of the pool the drill
    deck has (quiz_logic.band_balance_weights()), each magnitude band is asked
    as often as it was when Listening could play only the deck, at every dial
    level and within a shared link's range. Empty when the pool is the deck.
    """
    deck = get_language_numbers(lang_code, system)
    return quiz_logic.band_balance_weights(pool, [num for num in pool if num in deck])


def _system_has_audio(lang_code, system_key):
    """Whether the Listening quiz may use this system's deck."""
    system = get_number_system(lang_code, system_key) or {}
    return bool(system.get("has_audio", True))


def _audio_number_system(lang_code):
    """The system a Listening session runs on.

    Listening MP3s are per language, not per system, so a system that declares
    no audio (traditional Welsh) falls back to the default deck rather than
    handing the player numbers it cannot pronounce.
    """
    active = _session_number_system(lang_code)
    if _system_has_audio(lang_code, active):
        return active
    return get_default_number_system(lang_code)


def _number_system_context(lang_code, active=None):
    """What a template needs to talk about this language's numeral systems.

    None when the language has fewer than two declared systems — the control,
    the label and the notice are then structurally absent rather than rendered
    as a dead one-option widget.
    """
    systems = get_number_systems(lang_code)
    if len(systems) < 2:
        return None

    ready = {system["key"] for system in get_ready_number_systems(lang_code)}
    active_key = resolve_number_system(lang_code, active)

    options = [
        {
            "key": system["key"],
            "label": _number_system_label(lang_code, system["key"]),
            "desc": _number_system_desc(lang_code, system["key"]),
            "active": system["key"] == active_key,
        }
        for system in systems
        if system["key"] in ready
    ]

    active_label = _number_system_label(lang_code, active_key)
    notices = []
    if len(options) < 2:
        # Only one system is usable, so say which one this drill is — the whole
        # point of naming it is that a learner shouldn't have to guess.
        notices.append(
            get_text("number_system_only_note", learn_language=lang_code).format(
                active_label
            )
        )
        for system in systems:
            if system["key"] in ready:
                continue
            notices.append(
                get_text(
                    "number_system_unavailable_note", learn_language=lang_code
                ).format(_number_system_label(lang_code, system["key"]))
            )

    return {
        "active": active_key,
        "active_label": active_label,
        # What the active system is *for*, so a compact picker (the menu tile)
        # can explain the choice without repeating both blurbs.
        "active_desc": _number_system_desc(lang_code, active_key),
        "options": options,
        "has_choice": len(options) > 1,
        "notices": notices,
    }


def _number_system_range_notice(lang_code, system_key, numbers):
    """Notice for a system that covers less than the language's usual range.

    Two different shortfalls, and conflating them would overstate what the
    learner is getting: a system can stop early (traditional Welsh ends around
    100 where decimal runs to ten million), and it can also be *sparse* inside
    its range while speakers are still filling it in. A deck of 30 numbers
    described as "covers 1-100" would be a small lie.
    """
    if len(get_number_systems(lang_code)) < 2 or not numbers:
        return None
    default_numbers = get_language_numbers(lang_code)
    low, high = min(numbers), max(numbers)
    if high >= max(default_numbers):
        return None

    label = _number_system_label(lang_code, system_key)
    if len(numbers) < high - low + 1:
        return get_text("number_system_sparse_note", learn_language=lang_code).format(
            label, len(numbers), low, high
        )
    return get_text(
        "number_system_partial_range_note", learn_language=lang_code
    ).format(label, low, high)


def _other_system_answer(lang_code, number, exclude_system):
    """The same number's word in another of this language's systems.

    Used to tell a learner "that's the decimal form" instead of a bare wrong,
    which would be false — the answer is correct Welsh, just not the Welsh this
    drill asked for.
    """
    for system in get_number_systems(lang_code):
        if system["key"] == exclude_system:
            continue
        try:
            deck = get_language_numbers(lang_code, system["key"])
        except ValueError:
            continue
        word = deck.get(number)
        if word:
            yield system["key"], word


def _wrong_system_flash(lang_code, number, user_answer):
    """Flash text when the answer is right in the language's *other* system."""
    if not user_answer:
        return None
    active = _drill_number_system(lang_code)
    for system_key, word in _other_system_answer(lang_code, number, active):
        if quiz_logic.check_answer_advanced(user_answer, word):
            return get_text(
                "number_system_wrong_system_flash", learn_language=lang_code
            ).format(
                _number_system_label(lang_code, system_key),
                _number_system_label(lang_code, active),
            )
    return None


# ===== Per-number notes =====


def _notes_for(lang_code, numbers, when):
    """Notes to render for one surface, in the current UI language.

    `when="prompt"` is the guarded case: while the answer is still hidden, only
    notes that declare they reveal nothing *and* have been reviewed come back.
    """
    return get_notes(
        lang_code,
        system=_drill_number_system(lang_code),
        numbers=numbers,
        when=when,
        ui_lang=session.get("language", DEFAULT_UI_LANGUAGE),
    )


@app.route("/")
def index():
    """Language selection landing page."""
    # Create translated copy of language metadata
    translated_languages = {}
    for lang_code, lang_info in AVAILABLE_LANGUAGES.items():
        translated_languages[lang_code] = {
            **lang_info,  # Copy all properties
            "name": get_text(f"lang_{lang_code}_name"),
        }

    return render_template(
        "language_selection.html",
        languages=translated_languages,
        conjugation_langs=get_languages_with_conjugation(),
        get_text=get_text,
    )


@app.route("/<lang_code>")
def mode_selection(lang_code):
    """Mode selection page for a specific learning language."""
    # Validate language code
    if not is_language_ready(lang_code):
        # A file a browser or crawler asks for on its own (apple-touch-icon.png),
        # not a mistyped language: no message and no rewritten session cookie,
        # which could undo a request running alongside this one.
        if "." in lang_code:
            from flask import abort

            abort(404)
        flash(get_text("flash_invalid_language"), "error")
        return redirect(url_for("index"))

    # Store learning language in session
    session["learn_language"] = lang_code

    # `?system=` switches the numeral system from the menu tile's own toggle —
    # same param, same forgiving resolution, as on the number-practice config
    # screen below. The deck isn't rendered on this page; it's loaded only to
    # check it can be, since every tile behind it leads into that deck.
    number_system = _session_number_system(lang_code, request.args.get("system"))
    try:
        get_language_numbers(lang_code, number_system)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("index"))

    has_learn_materials = lang_code in get_languages_with_learn_materials()
    has_audio_mode = lang_code in get_languages_with_audio_mode() and _system_has_audio(
        lang_code, number_system
    )
    has_conjugation = lang_code in get_languages_with_conjugation()
    has_conjugation_materials = lang_code in get_languages_with_conjugation_materials()

    return render_template(
        "index.html",
        lang_code=lang_code,
        get_text=get_text,
        has_learn_materials=has_learn_materials,
        has_audio_mode=has_audio_mode,
        has_conjugation=has_conjugation,
        has_conjugation_materials=has_conjugation_materials,
        number_systems=_number_system_context(lang_code, number_system),
        reference_links=_reference_links(lang_code),
    )


# ===== Shareable drill presets =====
# A teacher pastes one URL into Moodle or Teams and a student lands straight in
# the configured drill, e.g. /es/numbers?range=1-100&mode=listening&magnitude=2
# The params fully determine the drill, so the link works from a cold browser
# with no session, no cookies and no account.

PRESET_PARAM_KEYS = ("mode", "range", "magnitude")

# The listening overview has no mode to pick — the drill it configures is the
# listening one — so a bare `?mode=` there must not start anything.
LISTEN_PRESET_PARAM_KEYS = ("range", "magnitude")

# Public mode names accepted in a link -> internal session mode. The listening
# drill is "audio" internally, but "listening" is what a teacher would write.
PRESET_MODE_ALIASES = {
    "easy": "easy",
    "advanced": "advanced",
    "hardcore": "hardcore",
    "listening": "audio",
    "listen": "audio",
    "audio": "audio",
}

PRESET_DEFAULT_MODE = "easy"

# Where listening degrades to when the language has no playable audio.
PRESET_NO_AUDIO_FALLBACK_MODE = "advanced"

# Fewest numbers a range may leave in the deck: easy mode draws its three
# distractors from the deck, and the no-repeat rule needs room to move.
MIN_PRESET_DECK = 4

# "1-100", tolerating the dashes a word processor produces.
_RANGE_RE = re.compile(r"^(\d+)\s*[-–—]\s*(\d+)$")


def _has_preset_params(keys=PRESET_PARAM_KEYS):
    """True when the URL carries at least one recognised preset param.

    Unknown params (utm_source and friends) must not start a drill. `keys`
    narrows the set for a page that accepts fewer of them.
    """
    return any(key in request.args for key in keys)


def _numbers_in_range(numbers, num_range):
    """The deck narrowed to an inclusive (low, high) range."""
    if not num_range:
        return numbers
    low, high = num_range
    return {num: word for num, word in numbers.items() if low <= num <= high}


def _parse_range(value, numbers):
    """Parse a "min-max" range against what the language actually has.

    Returns (range_or_None, notice_key_or_None). Decks are sparse above 1000,
    so a syntactically fine range can still leave too few numbers to build a
    quiz from — that falls back to the full deck just like garbage does.
    """
    if value is None:
        return None, None

    match = _RANGE_RE.match(value.strip())
    if not match:
        return None, "preset_notice_range"

    low, high = int(match.group(1)), int(match.group(2))
    if low > high:
        low, high = high, low

    if len(_numbers_in_range(numbers, (low, high))) < MIN_PRESET_DECK:
        return None, "preset_notice_range_empty"

    return (low, high), None


def _parse_magnitude(value):
    """Parse a magnitude dial value. Returns (level, notice_key_or_None)."""
    if value is None:
        return 1, None
    try:
        level = int(value)
    except (TypeError, ValueError):
        return 1, "preset_notice_magnitude"
    if level not in range(1, 6):
        return 1, "preset_notice_magnitude"
    return level, None


def _playable_audio_numbers(lang_code, numbers):
    """The subset of `numbers` we have a pre-generated MP3 for."""
    available = _available_audio_numbers(lang_code)
    return {num: word for num, word in numbers.items() if num in available}


def _parse_preset_system(lang_code):
    """Resolve `?system=` for a shared link. Returns (system, notice_key|None).

    A link asking for a system this language doesn't have (or whose deck is
    still incomplete) falls back to the default rather than 404-ing, so a
    pasted URL always lands the student in a working drill.
    """
    raw = (request.args.get("system") or "").strip().lower()
    resolved = resolve_number_system(lang_code, raw or None)
    if raw and raw != resolved:
        return resolved, "preset_notice_system"
    return resolved, None


def _parse_preset(lang_code, numbers):
    """Resolve the query params into a drill. Never raises.

    Returns (mode, magnitude_level, num_range, system, notices), where notices
    are already-translated strings for the inline banner.
    """
    notice_keys = []

    system, system_notice = _parse_preset_system(lang_code)
    if system_notice:
        notice_keys.append(system_notice)

    raw_mode = (request.args.get("mode") or "").strip().lower()
    mode = PRESET_MODE_ALIASES.get(raw_mode, PRESET_DEFAULT_MODE)
    if raw_mode and raw_mode not in PRESET_MODE_ALIASES:
        notice_keys.append("preset_notice_mode")

    num_range, range_notice = _parse_range(request.args.get("range"), numbers)
    if range_notice:
        notice_keys.append(range_notice)

    magnitude_level, magnitude_notice = _parse_magnitude(request.args.get("magnitude"))
    if magnitude_notice:
        notice_keys.append(magnitude_notice)

    # Listening needs the language flag, a system that has audio, and MP3s that
    # survive the range filter — otherwise the student gets a player with
    # nothing to play.
    if mode == "audio":
        ranged = _numbers_in_range(numbers, num_range)
        if (
            lang_code not in get_languages_with_audio_mode()
            or not _system_has_audio(lang_code, system)
            or not _playable_audio_numbers(lang_code, ranged)
        ):
            mode = PRESET_NO_AUDIO_FALLBACK_MODE
            notice_keys.append("preset_notice_no_audio")

    notices = [get_text(key, learn_language=lang_code) for key in notice_keys]
    return mode, magnitude_level, num_range, system, notices


def _seed_quiz_session(
    lang_code,
    mode,
    magnitude_level,
    num_range=None,
    system=None,
    source=quiz_stats.SOURCE_FORM,
):
    """Start a fresh quiz session, keeping only the UI language and any login.

    Shared by the two form-post seeders and the preset link path. The numeral
    system survives the clear the same way the login does: it describes what
    the learner is practising, not where they are in a round. `source` says
    which of those started it, for the usage counts (quiz_stats.py).
    """
    ui_language = session.get("language", DEFAULT_UI_LANGUAGE)
    saved_user = session.get("user")
    saved_system = session.get("number_system")
    # The challenges this person created or played, and the name they gave:
    # like the login, it describes who they are, not where they are in a round.
    saved_challenge_me = session.get("challenge_me")
    session.clear()
    session["language"] = ui_language
    if saved_user is not None:
        session["user"] = saved_user
    if saved_challenge_me is not None:
        session["challenge_me"] = saved_challenge_me
    session["learn_language"] = lang_code
    session["number_system"] = resolve_number_system(
        lang_code, system if system is not None else saved_system
    )
    # The system this drill asks in, for the whole drill. `number_system` is
    # the person's choice and may change before the drill ends.
    session["drill_system"] = session["number_system"]
    session["score"] = 0
    session["total_questions"] = 0
    session["asked_numbers"] = []
    # The numbers actually answered, in order: what the round was, should its
    # player send it to a friend (_finished_drill()). Not `asked_numbers`,
    # which also holds questions cleared without an answer.
    session["answered_numbers"] = []
    session["mode"] = mode
    session["magnitude_level"] = magnitude_level
    if num_range:
        session["number_range"] = list(num_range)
    session["quiz_start_time"] = time.time()
    session["quiz_run"] = quiz_stats.new_run_token()
    session["quiz_source"] = source


def _count_answer():
    """Count one answered question, and on the first, the drill as started.

    Counting the drill here rather than in `_seed_quiz_session()` is what
    keeps crawlers out of the usage counts: a shared drill link seeds a
    session on a plain GET, but only a person submits an answer.

    Every caller still has the question mounted, so this is also where the
    answered number is recorded. Not in a friend challenge, which is already
    a challenge, and whose session holds no list of its numbers.
    """
    number = session.get("current_number")
    if not session.get("challenge") and number is not None:
        session["answered_numbers"] = [*session.get("answered_numbers", []), number]
    session["total_questions"] = session.get("total_questions", 0) + 1
    if session["total_questions"] == 1:
        quiz_stats.record_started(
            session.get("quiz_run"),
            session.get("learn_language"),
            session.get("mode"),
            _drill_number_system(session.get("learn_language")),
            session.get("quiz_source", quiz_stats.SOURCE_FORM),
        )


def _count_revealed_question():
    """Reveal the mounted question, counting it as a wrong answer, once.

    A second Reveal (a double tap, or Back and Reveal again) finds it already
    revealed and counts nothing, and a Reveal with no question mounted has
    nothing to count: either would end the round a question early, and put
    a number twice into the round a friend is sent (answered_numbers).
    """
    if "current_number" not in session or session.get("current_revealed"):
        return
    _count_answer()
    session["current_revealed"] = True


def _session_numbers(lang_code, listening=False):
    """The deck for the running quiz.

    The language's numbers in the session's numeral system, narrowed to the
    session's range when the quiz was started from a link that set one. Every
    question of the drill goes through here, so question 2 stays in the
    teacher's system and range just like question 1. A Listening drill
    (`listening`) has the numbers recorded beyond the deck too; the caller
    narrows them to the clips on disk.
    """
    load = get_listening_numbers if listening else get_language_numbers
    numbers = load(lang_code, _drill_number_system(lang_code))
    num_range = session.get("number_range")
    if not num_range or len(num_range) != 2:
        return numbers
    # Never hand back an empty deck: a stale range must not blank the quiz.
    return _numbers_in_range(numbers, (num_range[0], num_range[1])) or numbers


def _next_question(lang_code, deck):
    """(number, word) for the running drill's next question.

    A friend challenge fixes its numbers in advance, so both players get the
    same round; every other drill draws at random exactly as it always has.
    A planned number this drill's deck doesn't have (a deck changed under a
    running round) gets a random stand-in rather than breaking the round.
    """
    asked_numbers = session.get("asked_numbers", [])
    exclude = asked_numbers
    magnitude_level = session.get("magnitude_level", 1)
    running = session.get("challenge")
    if running:
        planned = _challenge_numbers(running)
        # Counted by answers, not by questions shown: a question cleared
        # without one (an empty submission, Listening's Next before a reveal)
        # comes back, rather than letting a player pass the planned numbers by.
        index = session.get("total_questions", 0)
        if index < len(planned) and planned[index] in deck:
            return planned[index], deck[planned[index]]
        # The stand-in is drawn at the challenge's level, not this player's
        # dial, and is never a number still to come.
        exclude = [*asked_numbers, *planned[index + 1 :]]
        magnitude_level = challenge.CHALLENGE_MAGNITUDE.get(session.get("mode"), 1)
    return quiz_logic.get_random_question(
        deck,
        exclude,
        magnitude_level=magnitude_level,
        usage_weights=_session_usage_weights(lang_code, deck),
    )


def _challenge_numbers(running):
    """The running challenge's numbers, worked out again from its token.

    Not kept in the session: the cookie is signed, not encrypted, so a list
    there would be every answer of a Listening round in one place. Drawn from
    _challenge_deck(), which reads nothing from this player's session, so it is
    the round everyone else plays.
    """
    ch = challenge.Challenge.decode(running.get("token"), app.secret_key)
    system, deck = _challenge_deck(ch)
    if deck is None:
        return []
    weights = (
        _listening_band_weights(ch.lang, system, deck) if ch.mode == "audio" else None
    )
    return challenge.planned_numbers(ch, deck, weights)


def _question_options(deck, number, correct_answer):
    """Easy mode's four options: seeded in a challenge, so both players see one."""
    running = session.get("challenge")
    rng = challenge.options_rng(running["seed"], number) if running else None
    return quiz_logic.generate_multiple_choice(deck, number, correct_answer, rng=rng)


@app.route("/<lang_code>/numbers")
def number_modes(lang_code):
    """Number-practice page: pick a difficulty (easy/advanced/hardcore).

    Split out of the language menu so it has its own URL and browser Back
    returns to the language menu rather than the landing page.
    """
    if not is_language_ready(lang_code):
        flash(get_text("flash_invalid_language"), "error")
        return redirect(url_for("index"))

    session["learn_language"] = lang_code

    # `?system=` picks the numeral system without starting anything: it is
    # deliberately not a preset param, so this URL still renders the config
    # screen (and stays indexable) rather than dropping into a drill.
    number_system = _session_number_system(lang_code, request.args.get("system"))

    try:
        numbers = get_language_numbers(lang_code, number_system)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("index"))

    # A shared preset link renders the drill itself instead of this page.
    if _has_preset_params():
        return _start_preset_drill(lang_code, numbers)

    has_learn_materials = lang_code in get_languages_with_learn_materials()

    range_notice = _number_system_range_notice(lang_code, number_system, numbers)

    return render_template(
        "numbers.html",
        lang_code=lang_code,
        get_text=get_text,
        has_learn_materials=has_learn_materials,
        magnitude_level=session.get("magnitude_level", 1),
        number_systems=_number_system_context(lang_code, number_system),
        number_system_range_notice=range_notice,
        # A deck that lives entirely under 100 weights every magnitude level
        # identically, so the dial would be a control that does nothing.
        show_magnitude=quiz_logic.spans_multiple_magnitudes(numbers),
        reference_links=_reference_links(lang_code),
    )


# ===== Printable worksheets =====
# A teacher configures a sheet at /<lang>/worksheet, prints it on paper and
# hands it out. Everything on the sheet is a pure function of the URL
# (language, range, count, direction, seed), so re-opening that URL next term
# reprints the identical sheet — answer key included. Every number word is
# read straight out of the language's verified NUMBERS deck; nothing here
# builds a number word from rules.

WORKSHEET_PARAM_KEYS = (
    "count",
    "direction",
    "format",
    "range",
    "min",
    "max",
    "seed",
)

# `?format=pdf` renders the sheet server-side; anything else is the HTML page.
WORKSHEET_FORMAT_PDF = "pdf"
WORKSHEET_FORMATS = ("html", WORKSHEET_FORMAT_PDF)

# URL value -> internal direction. The short aliases are for a hand-typed URL.
WORKSHEET_DIRECTIONS = {
    "digits_to_words": "digits_to_words",
    "words_to_digits": "words_to_digits",
    "to_words": "digits_to_words",
    "to_digits": "words_to_digits",
}
WORKSHEET_DEFAULT_DIRECTION = "digits_to_words"

WORKSHEET_COUNT_DEFAULT = 20
WORKSHEET_COUNT_MIN = 1
WORKSHEET_COUNT_MAX = 60

# Sheet IDs get read off a printout and retyped, so the alphabet leaves out
# the characters that look alike in print (0/o, 1/l).
WORKSHEET_SEED_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"
WORKSHEET_SEED_LENGTH = 6

# What we accept back as a seed. Anything else is treated as no seed at all.
_WORKSHEET_SEED_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

# Answer lengths above these stop fitting in a column on a portrait page, so
# the sheet drops to fewer, wider columns.
WORKSHEET_TWO_COLUMN_MAX_CHARS = 28
WORKSHEET_KEY_THREE_COLUMN_MAX_CHARS = 18
WORKSHEET_KEY_TWO_COLUMN_MAX_CHARS = 40


def _text_for_language(lang_code):
    """``get_text`` bound to one learn language.

    Worksheet pages are anonymous and stateless — the language comes from the
    URL, not the session — so LANGUAGE_NAME_PLACEHOLDER has to be resolved
    against `lang_code` explicitly.
    """

    def text(key):
        return get_text(key, learn_language=lang_code)

    return text


def _worksheet_pdf_bytes(html):
    """Render a worksheet's HTML to PDF bytes. Raises if PDF support is broken.

    WeasyPrint is imported here rather than at module scope so a machine
    without its native libraries (pango/harfbuzz) still boots the whole app —
    only the PDF path fails, and the route degrades to the HTML sheet.

    The stylesheet is handed over from disk instead of being left as a <link>
    in the template: its URL is an app route, and letting the PDF renderer
    fetch it over HTTP would have a worker call back into itself.
    """
    from weasyprint import CSS, HTML

    stylesheet = os.path.join(app.static_folder, "css", "worksheet.css")
    # base_url is the static dir so any future relative asset resolves from
    # disk; url_fetcher is never asked for an http:// URL as things stand.
    return HTML(string=html, base_url=app.static_folder).write_pdf(
        stylesheets=[CSS(filename=stylesheet)]
    )


# ===== Worksheet PDF cache and render budget =====
# A rendered sheet is a pure function of (language, UI language, direction,
# count, range, seed) — the same property the byte-identical test pins — so it
# can be cached and served without going near WeasyPrint.
#
# This is not only a speed-up. One sheet costs roughly 0.8s (10 exercises) to
# 6.5s (the 60-exercise maximum) of CPU, dominated by the multi-column
# balancing in worksheet.css; prod runs three *sync* gunicorn workers, and the
# route is anonymous. Three concurrent renders and the site serves nothing else
# — not a quiz, not /login. The cache absorbs genuine repeat traffic (a teacher
# reloading, a portal re-downloading, the batch tool re-running) and the budget
# below bounds what a script asking for endless fresh seeds can take.
#
# The cache lives under instance/, which prod bind-mounts, so all three workers
# share one copy of it and it survives a restart.
WORKSHEET_PDF_CACHE_MAX_FILES = 2000
_WORKSHEET_PDF_BUDGET_WINDOW = 60.0

# A cache dir of None disables caching and a budget of 0 disables the limit.
# The tests want a real render every time, and for the batch tool spending the
# CPU is the entire point of running it.
app.config.setdefault(
    "WORKSHEET_PDF_CACHE_DIR", os.path.join(app.instance_path, "worksheet_pdf")
)
app.config.setdefault(
    "WORKSHEET_PDF_BUDGET", int(os.getenv("WORKSHEET_PDF_BUDGET", "10"))
)

_worksheet_pdf_renders = deque()
_worksheet_pdf_lock = threading.Lock()


def _worksheet_pdf_cache_key(lang_code, sheet):
    """Everything the rendered bytes depend on, hashed.

    The UI language belongs in the key: the sheet's chrome — the instructions,
    the Name/Class/Date labels — is rendered in it, so an English and a German
    request for the same sheet are different documents. So does the numeral
    system: the same numbers in traditional Welsh are entirely different words,
    and serving one from the other's cache entry would print the wrong sheet.
    And so do the words themselves: the URL names the same sheet after a deck
    word is corrected, and the cache lives across deploys, so without them a
    fixed spelling would go on printing the old way.
    """
    parts = (
        lang_code,
        sheet.get("system") or "",
        session.get("language", DEFAULT_UI_LANGUAGE),
        sheet["direction"],
        str(sheet["count"]),
        f"{sheet['range_low']}-{sheet['range_high']}",
        sheet["seed"],
        *(item["word"] for item in sheet.get("exercises", ())),
    )
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _worksheet_pdf_cached(key):
    """The cached bytes for this sheet, or None when it isn't cached."""
    cache_dir = app.config["WORKSHEET_PDF_CACHE_DIR"]
    if not cache_dir:
        return None
    try:
        with open(os.path.join(cache_dir, f"{key}.pdf"), "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _worksheet_pdf_store(key, pdf):
    """Cache a rendered sheet. Never raises — a full disk must not 500."""
    cache_dir = app.config["WORKSHEET_PDF_CACHE_DIR"]
    if not cache_dir:
        return
    try:
        os.makedirs(cache_dir, exist_ok=True)
        # Write somewhere unique and rename into place: with three workers on
        # one directory, a reader must never catch a half-written file.
        tmp = os.path.join(cache_dir, f".{key}.{os.getpid()}")
        with open(tmp, "wb") as handle:
            handle.write(pdf)
        os.replace(tmp, os.path.join(cache_dir, f"{key}.pdf"))
        _worksheet_pdf_trim(cache_dir)
    except OSError:
        app.logger.warning("Could not cache worksheet PDF", exc_info=True)


def _worksheet_pdf_trim(cache_dir):
    """Bound the cache, oldest out first."""
    entries = [e for e in os.scandir(cache_dir) if e.name.endswith(".pdf")]
    if len(entries) <= WORKSHEET_PDF_CACHE_MAX_FILES:
        return
    entries.sort(key=lambda entry: entry.stat().st_mtime)
    for entry in entries[: len(entries) - WORKSHEET_PDF_CACHE_MAX_FILES]:
        try:
            os.unlink(entry.path)
        except OSError:
            pass


def _worksheet_pdf_budget_ok():
    """Whether this worker may spend CPU on another render right now."""
    budget = app.config["WORKSHEET_PDF_BUDGET"]
    if not budget:
        return True
    now = time.monotonic()
    with _worksheet_pdf_lock:
        while (
            _worksheet_pdf_renders
            and now - _worksheet_pdf_renders[0] > _WORKSHEET_PDF_BUDGET_WINDOW
        ):
            _worksheet_pdf_renders.popleft()
        if len(_worksheet_pdf_renders) >= budget:
            return False
        _worksheet_pdf_renders.append(now)
        return True


def _worksheet_pdf_filename(lang_code, sheet):
    """A filename a teacher can tell apart in a downloads folder.

    Carries the direction as well as the range: a batch run drops both
    directions of the same range into one directory.
    """
    span = f"{sheet['range_low']}-{sheet['range_high']}"
    direction = sheet["direction"].replace("_", "-")
    return f"diminumero-{lang_code}-numbers-{span}-{direction}-{sheet['seed']}.pdf"


def _mint_worksheet_seed():
    """A fresh sheet ID."""
    return "".join(
        secrets.choice(WORKSHEET_SEED_ALPHABET) for _ in range(WORKSHEET_SEED_LENGTH)
    )


def _worksheet_rng(seed):
    """The random generator a sheet's seed fixes.

    Hashing the seed here, rather than handing the string to random.seed(),
    keeps the draw independent of how CPython happens to turn text into
    Mersenne Twister state — a sheet printed today must reprint identically
    after an interpreter upgrade.
    """
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _worksheet_range_arg(numbers):
    """The requested range as a "min-max" string, from either spelling.

    The setup form submits two number inputs (min/max) so it needs no JS; a
    hand-written link more likely carries the same `range=1-100` the drill
    links use. A one-sided form entry is completed from the deck's bounds.
    """
    raw = request.args.get("range")
    if raw is not None and raw.strip():
        return raw
    low = (request.args.get("min") or "").strip()
    high = (request.args.get("max") or "").strip()
    if not low and not high:
        return None
    return f"{low or min(numbers)}-{high or max(numbers)}"


def _parse_worksheet_range(value, numbers):
    """Parse a "min-max" range against what the language actually has.

    Returns (range_or_None, notice_key_or_None). Decks are sparse above 1000,
    so a syntactically fine range can still contain no numbers at all — that
    falls back to the whole deck just like garbage does.
    """
    if value is None:
        return None, None

    match = _RANGE_RE.match(value.strip())
    if not match:
        return None, "worksheet_notice_range"

    low, high = int(match.group(1)), int(match.group(2))
    if low > high:
        low, high = high, low

    if not _numbers_in_range(numbers, (low, high)):
        return None, "worksheet_notice_range_empty"

    return (low, high), None


def _parse_worksheet_count(value):
    """Parse the exercise count. Returns (count, notice_key_or_None).

    A field the teacher left blank is not a mistake — it just means "default".
    """
    if value is None or not str(value).strip():
        return WORKSHEET_COUNT_DEFAULT, None
    try:
        count = int(value)
    except (TypeError, ValueError):
        return WORKSHEET_COUNT_DEFAULT, "worksheet_notice_count"
    if count < WORKSHEET_COUNT_MIN:
        return WORKSHEET_COUNT_MIN, "worksheet_notice_count"
    if count > WORKSHEET_COUNT_MAX:
        return WORKSHEET_COUNT_MAX, "worksheet_notice_count"
    return count, None


def _build_worksheet(numbers, seed):
    """Resolve the query params into a sheet. Never raises.

    The draw is a shuffle of the in-range numbers seeded from `seed` alone, so
    the same seed and range always produce the same sequence and the exercise
    count only decides how much of it gets printed.
    """
    notice_keys = []

    raw_direction = (request.args.get("direction") or "").strip().lower()
    direction = WORKSHEET_DIRECTIONS.get(raw_direction, WORKSHEET_DEFAULT_DIRECTION)
    if raw_direction and raw_direction not in WORKSHEET_DIRECTIONS:
        notice_keys.append("worksheet_notice_direction")

    raw_format = (request.args.get("format") or "").strip().lower()
    sheet_format = raw_format if raw_format in WORKSHEET_FORMATS else "html"
    if raw_format and raw_format not in WORKSHEET_FORMATS:
        notice_keys.append("worksheet_notice_format")

    num_range, range_notice = _parse_worksheet_range(
        _worksheet_range_arg(numbers), numbers
    )
    if range_notice:
        notice_keys.append(range_notice)

    count, count_notice = _parse_worksheet_count(request.args.get("count"))
    if count_notice:
        notice_keys.append(count_notice)

    pool = sorted(_numbers_in_range(numbers, num_range))
    if count > len(pool):
        count = len(pool)
        notice_keys.append("worksheet_notice_count_capped")

    rng = _worksheet_rng(seed)
    rng.shuffle(pool)

    # The words come from the deck, never from a rule.
    exercises = [
        {"index": index, "number": number, "word": numbers[number]}
        for index, number in enumerate(pool[:count], start=1)
    ]

    longest = max((len(item["word"]) for item in exercises), default=0)
    low, high = num_range if num_range else (min(numbers), max(numbers))

    return {
        "exercises": exercises,
        "direction": direction,
        "format": sheet_format,
        "count": count,
        "range": num_range,
        "range_low": low,
        "range_high": high,
        "seed": seed,
        "columns": 2 if longest <= WORKSHEET_TWO_COLUMN_MAX_CHARS else 1,
        "key_columns": (
            3
            if longest <= WORKSHEET_KEY_THREE_COLUMN_MAX_CHARS
            else 2
            if longest <= WORKSHEET_KEY_TWO_COLUMN_MAX_CHARS
            else 1
        ),
        "notice_keys": notice_keys,
    }


@app.route("/<lang_code>/worksheet")
def worksheet(lang_code):
    """Printable number worksheet: the setup form, or the sheet it describes.

    Anonymous GET, no login and no session state — a teacher must be able to
    open, print and re-open this from any browser. With no worksheet params
    this is the setup form; with params it is the sheet itself, rendered from
    a standalone print template (no nav, no ads, no cookie banner).
    """
    if not is_language_ready(lang_code):
        flash(get_text("flash_invalid_language"), "error")
        return redirect(url_for("index"))

    # Worksheets are anonymous and stateless, so the numeral system comes from
    # the URL rather than the session — a printed sheet has to be reproducible
    # from its link alone.
    system = resolve_number_system(lang_code, request.args.get("system"))
    system_arg = system if system != get_default_number_system(lang_code) else None

    try:
        numbers = get_language_numbers(lang_code, system)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("index"))

    text = _text_for_language(lang_code)

    if not any(key in request.args for key in WORKSHEET_PARAM_KEYS):
        return render_template(
            "worksheet.html",
            lang_code=lang_code,
            get_text=text,
            deck_min=min(numbers),
            deck_max=max(numbers),
            count_default=WORKSHEET_COUNT_DEFAULT,
            count_min=WORKSHEET_COUNT_MIN,
            count_max=WORKSHEET_COUNT_MAX,
            default_direction=WORKSHEET_DEFAULT_DIRECTION,
            number_systems=_number_system_context(lang_code, system),
        )

    # A sheet with no seed can't be reprinted, so mint one and bounce to the
    # URL that can. Only the seed changes, so the teacher lands on the sheet
    # they asked for and the address bar now holds the reprintable link.
    seed = (request.args.get("seed") or "").strip()
    if not _WORKSHEET_SEED_RE.match(seed):
        carried = {
            key: value
            for key, value in request.args.items()
            if key in WORKSHEET_PARAM_KEYS and key != "seed"
        }
        return redirect(
            url_for(
                "worksheet",
                lang_code=lang_code,
                seed=_mint_worksheet_seed(),
                system=system_arg,
                **carried,
            )
        )

    sheet = _build_worksheet(numbers, seed)
    sheet["system"] = system
    notices = [text(key) for key in sheet["notice_keys"]]

    # The footer prints the canonical spelling of this sheet's URL, so a
    # printout is enough to get the sheet back even without the original link.
    # The PDF and the page share it: both are the same sheet.
    canonical_args = {
        "count": sheet["count"],
        "direction": sheet["direction"],
        "range": (
            f"{sheet['range'][0]}-{sheet['range'][1]}" if sheet["range"] else None
        ),
        # Carried so a reprint of a non-default system's sheet prints the same
        # words; omitted for the default system, which keeps every existing
        # worksheet URL byte-for-byte what it was.
        "system": system_arg,
        "seed": sheet["seed"],
    }
    sheet_path = url_for("worksheet", lang_code=lang_code, **canonical_args)
    sheet_url = SITE_URL.rstrip("/") + sheet_path

    # Notes ride along on the answer key, never on the exercise side: the key
    # is the page the teacher reads, and it already carries every answer.
    sheet_notes = get_notes(
        lang_code,
        system=system,
        numbers=[item["number"] for item in sheet["exercises"]],
        when="reference",
        ui_lang=session.get("language", DEFAULT_UI_LANGUAGE),
    )

    if sheet["format"] == WORKSHEET_FORMAT_PDF:
        cache_key = _worksheet_pdf_cache_key(lang_code, sheet)
        pdf = _worksheet_pdf_cached(cache_key)

        if pdf is None and not _worksheet_pdf_budget_ok():
            # This worker has rendered enough for one minute. A render holds a
            # sync worker for seconds, so past the budget the printable page —
            # which does the same job through the browser — is a far better
            # answer than queueing more CPU ahead of everyone else's request.
            notices = notices + [text("worksheet_notice_pdf_failed")]
        elif pdf is None:
            try:
                pdf = _worksheet_pdf_bytes(
                    render_template(
                        "worksheet_sheet.html",
                        lang_code=lang_code,
                        get_text=text,
                        sheet=sheet,
                        notices=[],
                        sheet_url=sheet_url,
                        notes=sheet_notes,
                        pdf_mode=True,
                    )
                )
            except Exception:
                # A missing native library or font must not take the feature
                # down: the printable page does the same job in the browser.
                app.logger.exception("Worksheet PDF rendering failed for %s", lang_code)
                notices = notices + [text("worksheet_notice_pdf_failed")]
            else:
                _worksheet_pdf_store(cache_key, pdf)

        if pdf is not None:
            return Response(
                pdf,
                mimetype="application/pdf",
                headers={
                    "Content-Disposition": (
                        "attachment; "
                        f'filename="{_worksheet_pdf_filename(lang_code, sheet)}"'
                    )
                },
            )

    return render_template(
        "worksheet_sheet.html",
        lang_code=lang_code,
        get_text=text,
        sheet=sheet,
        notices=notices,
        sheet_url=sheet_url,
        notes=sheet_notes,
        pdf_url=url_for(
            "worksheet", lang_code=lang_code, format="pdf", **canonical_args
        ),
    )


@app.route("/set_language/<lang>")
def set_language(lang):
    """Set the UI language preference (not learning language)."""
    if lang in SUPPORTED_UI_LANGUAGES:
        session["language"] = lang
    return redirect(_language_switch_target(request.referrer) or url_for("index"))


# The route each session mode's drill runs on.
QUIZ_ENDPOINTS = {
    "easy": "quiz_easy",
    "advanced": "quiz_advanced",
    "hardcore": "quiz_hardcore",
    "audio": "listen_quiz",
}

# The pages a preset link starts a drill on, and the params that make it one.
_PRESET_PAGES = {
    "number_modes": PRESET_PARAM_KEYS,
    "listen_modes": LISTEN_PRESET_PARAM_KEYS,
}


def _language_switch_target(referrer):
    """Where /set_language/ sends a person back to, or None for the home page.

    The page they came from, but not with its ?hl= still on, which would switch
    straight back to the language just left. And not to the preset link that
    started the drill they are in: that URL starts it again, so they go to the
    drill's own route instead, where their question is still waiting.
    """
    if not referrer:
        return None
    try:
        parts = urlsplit(referrer)
    except ValueError:
        # The Referer is whatever the client sent ("http://[bad/").
        return None
    query = parse_qsl(parts.query, keep_blank_values=True)
    drill = _running_drill_url(parts.path, {key for key, _ in query})
    if drill:
        return drill
    query = [(key, value) for key, value in query if key != UI_LANGUAGE_PARAM]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _running_drill_url(path, query_keys):
    """The route of the session's drill if `path` is the preset link for it."""
    try:
        endpoint, view_args = app.create_url_adapter(request).match(path, method="GET")
    except HTTPException:
        return None
    preset_keys = _PRESET_PAGES.get(endpoint)
    if not preset_keys or query_keys.isdisjoint(preset_keys):
        return None
    lang_code = view_args.get("lang_code")
    mode = session.get("mode")
    if session.get("learn_language") != lang_code or mode not in QUIZ_ENDPOINTS:
        return None
    return url_for(QUIZ_ENDPOINTS[mode], lang_code=lang_code)


def _results_redirect(lang_code):
    """Redirect to results, marking session for splash overlays if earned."""
    quiz_start_time = session.get("quiz_start_time")
    elapsed = time.time() - quiz_start_time if quiz_start_time else None
    mode = session.get("mode", "easy")
    speed_limits = {
        "easy": SPEED_BONUS_TIME_EASY,
        "advanced": SPEED_BONUS_TIME_ADVANCED,
        "hardcore": SPEED_BONUS_TIME_HARDCORE,
        "audio": SPEED_BONUS_TIME_ADVANCED,
    }
    speed_limit = speed_limits.get(mode, SPEED_BONUS_TIME_EASY)

    score = session.get("score", 0)
    score_percentage = (
        (score / QUESTIONS_PER_QUIZ) * 100 if QUESTIONS_PER_QUIZ > 0 else 0
    )

    if score_percentage == 100:
        session["show_perfect_splash"] = True
    if elapsed is not None and elapsed < speed_limit and score_percentage > 80:
        session["show_speed_splash"] = True
    # The round's time, kept for sending it as a challenge: the results page
    # works it out again on every view, and the time spent there isn't the
    # round's. Once only, so a last answer sent twice doesn't move it.
    if elapsed is not None and "quiz_seconds" not in session:
        session["quiz_seconds"] = int(elapsed)

    quiz_stats.record_finished(session.get("quiz_run"))
    return redirect(url_for("results", lang_code=lang_code))


@app.route("/<lang_code>/start", methods=["POST"])
def start_quiz(lang_code):
    """Initialize a new quiz session."""
    # Validate language code
    if not is_language_ready(lang_code):
        flash(get_text("flash_invalid_language"), "error")
        return redirect(url_for("index"))

    # Get mode from form (default to easy if not specified)
    mode = request.form.get("mode", "easy")

    # Validate mode
    if mode not in ["easy", "advanced", "hardcore"]:
        flash(get_text("flash_invalid_mode"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    # Read magnitude level from form, validate (int 1-5, default 1)
    magnitude_level, _ = _parse_magnitude(request.form.get("magnitude_level"))

    # The config screen's forms carry the numeral system.
    system = resolve_number_system(
        lang_code, request.form.get("system") or session.get("number_system")
    )
    try:
        numbers = get_language_numbers(lang_code, system)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))
    # Try again after a drill started from a shared link (?range=) keeps its
    # range, as Listening's does; the config screen's Start sends none.
    num_range, _ = _parse_range(request.form.get("range"), numbers)

    _seed_quiz_session(lang_code, mode, magnitude_level, num_range, system=system)

    # Redirect to appropriate quiz
    if mode == "easy":
        return redirect(url_for("quiz_easy", lang_code=lang_code))
    elif mode == "advanced":
        return redirect(url_for("quiz_advanced", lang_code=lang_code))
    elif mode == "hardcore":
        return redirect(url_for("quiz_hardcore", lang_code=lang_code))


@app.route("/<lang_code>/quiz/easy", methods=["GET", "POST"])
def quiz_easy(lang_code):
    """Easy mode quiz page - multiple choice with 4 options."""

    # Validate language and session
    if not is_language_ready(lang_code) or session.get("learn_language") != lang_code:
        return redirect(url_for("index"))

    # Ensure user is in easy mode
    if session.get("mode") != "easy":
        return redirect(url_for("mode_selection", lang_code=lang_code))

    # Load numbers for this language (narrowed to a shared link's range)
    try:
        numbers = _session_numbers(lang_code)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    if request.method == "POST":
        # Process the submitted answer
        user_answer = request.form.get("answer")
        correct_answer = session.get("correct_answer")
        if user_answer and correct_answer:
            is_correct = quiz_logic.check_answer(user_answer, correct_answer)

            if is_correct:
                session["score"] = session.get("score", 0) + 1
                flash(
                    get_text("flash_correct").format(
                        get_feedback_expression(lang_code)
                    ),
                    "success",
                )
            else:
                flash(get_text("flash_incorrect").format(correct_answer), "error")

            _count_answer()

        # Clear current question so next GET generates a new one
        session.pop("current_number", None)
        session.pop("correct_answer", None)
        session.pop("current_options", None)  # Clear options too

        # Check if quiz is complete
        if session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ:
            return _results_redirect(lang_code)

        # Continue to next question
        return redirect(url_for("quiz_easy", lang_code=lang_code))

    # GET request - display question
    # Check if quiz should end
    # End the quiz only once no question is still mounted. After a reveal the
    # current question stays in the session (with total already incremented) so
    # it must still render; the "next" POST is what clears it and ends the round.
    if (
        "current_number" not in session
        and session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ
    ):
        return redirect(url_for("results", lang_code=lang_code))

    # Check if we already have a current question (page refresh)
    if (
        "current_number" in session
        and "correct_answer" in session
        and "current_options" in session
    ):
        number = session["current_number"]
        correct_answer = session["correct_answer"]
        options = session["current_options"]
    else:
        # Generate new question
        number, correct_answer = _next_question(lang_code, numbers)

        # Generate multiple choice options
        options = _question_options(numbers, number, correct_answer)

        # Store in session
        session["current_number"] = number
        session["correct_answer"] = correct_answer
        session["current_options"] = options

        # Update asked numbers
        if "asked_numbers" not in session:
            session["asked_numbers"] = []
        session["asked_numbers"].append(number)

    # Get current progress
    score = session.get("score", 0)
    total = session.get("total_questions", 0)

    return render_template(
        "quiz_easy.html",
        number=number,
        options=options,
        score=score,
        total=total,
        max_questions=QUESTIONS_PER_QUIZ,
        lang_code=lang_code,
        get_text=get_text,
        notes=_notes_for(lang_code, number, "prompt"),
    )


@app.route("/<lang_code>/quiz/advanced", methods=["GET", "POST"])
def quiz_advanced(lang_code):
    """Advanced mode quiz page - text input with live validation."""

    # Validate language and session
    if not is_language_ready(lang_code) or session.get("learn_language") != lang_code:
        return redirect(url_for("index"))

    # Ensure user is in advanced mode
    if session.get("mode") != "advanced":
        return redirect(url_for("mode_selection", lang_code=lang_code))

    # Load numbers for this language (narrowed to a shared link's range)
    try:
        numbers = _session_numbers(lang_code)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    if request.method == "POST":
        # Two-step reveal: mark the question as revealed and re-render the same
        # question so the modal can show the answer. Counts as a wrong attempt.
        if "reveal" in request.form:
            _count_revealed_question()
            return redirect(url_for("quiz_advanced", lang_code=lang_code))

        # Advance from a revealed question. The wrong attempt was already
        # recorded; the user must retype the shown answer before advancing (the
        # client enforces this too, but never trust the client). A wrong or
        # empty answer keeps the question mounted and revealed.
        if "next" in request.form:
            user_answer = request.form.get("answer", "").strip()
            correct_answer = session.get("correct_answer")
            if not (
                user_answer
                and correct_answer
                and quiz_logic.check_answer_advanced(user_answer, correct_answer)
            ):
                return redirect(url_for("quiz_advanced", lang_code=lang_code))
            session["current_revealed"] = False
            session.pop("current_number", None)
            session.pop("correct_answer", None)
            if session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ:
                return _results_redirect(lang_code)
            return redirect(url_for("quiz_advanced", lang_code=lang_code))

        # A revealed question has already counted as a wrong answer; only
        # `next` moves on. An answer from a page left open before the reveal
        # (Back) would count it a second time.
        if session.get("current_revealed"):
            return redirect(url_for("quiz_advanced", lang_code=lang_code))

        # Process the submitted answer
        user_answer = request.form.get("answer", "").strip()
        correct_answer = session.get("correct_answer")

        if user_answer and correct_answer:
            # Use word-by-word validation for final check
            is_correct = quiz_logic.check_answer_advanced(user_answer, correct_answer)

            if is_correct:
                session["score"] = session.get("score", 0) + 1
                flash(
                    get_text("flash_correct").format(
                        get_feedback_expression(lang_code)
                    ),
                    "success",
                )
            else:
                flash(get_text("flash_incorrect").format(correct_answer), "error")
                # If the answer is this number's word in the language's *other*
                # numeral system it isn't wrong Welsh, it is the wrong system —
                # say which, rather than leaving a correct word marked simply
                # incorrect.
                nudge = _wrong_system_flash(
                    lang_code, session.get("current_number"), user_answer
                )
                if nudge:
                    flash(nudge, "info")

            _count_answer()

        # Clear current question so next GET generates a new one
        session.pop("current_number", None)
        session.pop("correct_answer", None)
        session["current_revealed"] = False

        # Check if quiz is complete
        if session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ:
            return _results_redirect(lang_code)

        # Continue to next question
        return redirect(url_for("quiz_advanced", lang_code=lang_code))

    # GET request - display question
    # Check if quiz should end
    # End the quiz only once no question is still mounted. After a reveal the
    # current question stays in the session (with total already incremented) so
    # it must still render; the "next" POST is what clears it and ends the round.
    if (
        "current_number" not in session
        and session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ
    ):
        return redirect(url_for("results", lang_code=lang_code))

    # Check if we already have a current question (page refresh)
    if "current_number" in session and "correct_answer" in session:
        number = session["current_number"]
        correct_answer = session["correct_answer"]
    else:
        # Generate new question
        number, correct_answer = _next_question(lang_code, numbers)

        # Store in session
        session["current_number"] = number
        session["correct_answer"] = correct_answer

        # Update asked numbers
        if "asked_numbers" not in session:
            session["asked_numbers"] = []
        session["asked_numbers"].append(number)

    # Get current progress
    score = session.get("score", 0)
    total = session.get("total_questions", 0)

    revealed = bool(session.get("current_revealed"))

    return render_template(
        "quiz_advanced.html",
        number=number,
        correct_answer=correct_answer,
        revealed=revealed,
        score=score,
        total=total,
        max_questions=QUESTIONS_PER_QUIZ,
        lang_code=lang_code,
        get_text=get_text,
        # Once the answer is on screen there is nothing left to give away, so
        # the reveal is where a note can finally say what it knows.
        notes=_notes_for(lang_code, number, "revealed" if revealed else "prompt"),
    )


@app.route("/api/validate", methods=["POST"])
def validate_answer():
    """API endpoint for live validation of user input."""
    user_input = request.json.get("input", "")
    correct_answer = session.get("correct_answer", "")
    lang_code = session.get("learn_language", "")

    if not correct_answer:
        return jsonify({"error": "No active question"}), 400

    if not lang_code:
        return jsonify({"error": "No active language"}), 400

    validation = quiz_logic.validate_partial_answer(
        user_input, correct_answer, lang_code
    )

    return jsonify(validation)


@app.route("/<lang_code>/quiz/hardcore", methods=["GET", "POST"])
def quiz_hardcore(lang_code):
    """Hardcore mode quiz page - text input without intermediate feedback."""

    # Validate language and session
    if not is_language_ready(lang_code) or session.get("learn_language") != lang_code:
        return redirect(url_for("index"))

    # Ensure user is in hardcore mode
    if session.get("mode") != "hardcore":
        return redirect(url_for("mode_selection", lang_code=lang_code))

    # Load numbers for this language (narrowed to a shared link's range)
    try:
        numbers = _session_numbers(lang_code)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    if request.method == "POST":
        # Two-step reveal: mark the question as revealed and re-render the same
        # question so the modal can show the answer. Counts as a wrong attempt.
        if "reveal" in request.form:
            _count_revealed_question()
            return redirect(url_for("quiz_hardcore", lang_code=lang_code))

        # Advance from a revealed question. The wrong attempt was already
        # recorded; the user must retype the shown answer before advancing (the
        # client enforces this too, but never trust the client). A wrong or
        # empty answer keeps the question mounted and revealed.
        if "next" in request.form:
            user_answer = request.form.get("answer", "").strip()
            correct_answer = session.get("correct_answer")
            if not (
                user_answer
                and correct_answer
                and quiz_logic.check_answer_advanced(user_answer, correct_answer)
            ):
                return redirect(url_for("quiz_hardcore", lang_code=lang_code))
            session["current_revealed"] = False
            session.pop("current_number", None)
            session.pop("correct_answer", None)
            if session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ:
                return _results_redirect(lang_code)
            return redirect(url_for("quiz_hardcore", lang_code=lang_code))

        # A revealed question has already counted as a wrong answer; only
        # `next` moves on. An answer from a page left open before the reveal
        # (Back) would count it a second time.
        if session.get("current_revealed"):
            return redirect(url_for("quiz_hardcore", lang_code=lang_code))

        # Process the submitted answer
        user_answer = request.form.get("answer", "").strip()
        correct_answer = session.get("correct_answer")

        if user_answer and correct_answer:
            # Use advanced validation for final check
            is_correct = quiz_logic.check_answer_advanced(user_answer, correct_answer)

            if is_correct:
                session["score"] = session.get("score", 0) + 1
                flash(
                    get_text("flash_correct").format(
                        get_feedback_expression(lang_code)
                    ),
                    "success",
                )
            else:
                flash(get_text("flash_incorrect").format(correct_answer), "error")
                nudge = _wrong_system_flash(
                    lang_code, session.get("current_number"), user_answer
                )
                if nudge:
                    flash(nudge, "info")

            _count_answer()

        # Clear current question so next GET generates a new one
        session.pop("current_number", None)
        session.pop("correct_answer", None)
        session["current_revealed"] = False

        # Check if quiz is complete
        if session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ:
            return _results_redirect(lang_code)

        # Continue to next question
        return redirect(url_for("quiz_hardcore", lang_code=lang_code))

    # GET request - display question
    # Check if quiz should end
    # End the quiz only once no question is still mounted. After a reveal the
    # current question stays in the session (with total already incremented) so
    # it must still render; the "next" POST is what clears it and ends the round.
    if (
        "current_number" not in session
        and session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ
    ):
        return redirect(url_for("results", lang_code=lang_code))

    # Check if we already have a current question (page refresh)
    if "current_number" in session and "correct_answer" in session:
        number = session["current_number"]
        correct_answer = session["correct_answer"]
    else:
        # Generate new question
        number, correct_answer = _next_question(lang_code, numbers)

        # Store in session
        session["current_number"] = number
        session["correct_answer"] = correct_answer

        # Update asked numbers
        if "asked_numbers" not in session:
            session["asked_numbers"] = []
        session["asked_numbers"].append(number)

    # Get current progress
    score = session.get("score", 0)
    total = session.get("total_questions", 0)

    revealed = bool(session.get("current_revealed"))

    return render_template(
        "quiz_hardcore.html",
        number=number,
        correct_answer=correct_answer,
        revealed=revealed,
        score=score,
        total=total,
        max_questions=QUESTIONS_PER_QUIZ,
        lang_code=lang_code,
        get_text=get_text,
        notes=_notes_for(lang_code, number, "revealed" if revealed else "prompt"),
    )


# Bounded, though every caller has already checked the language is real.
@lru_cache(maxsize=32)
def _available_audio_numbers(lang_code):
    """The numbers (ints) we have a pre-generated MP3 for.

    Cached: the clips are committed and ship with the image, and listing a
    thousand files on every question and every reference page is disk work for
    nothing. A clip generated while the server runs is picked up on restart.
    """
    audio_dir = Path(app.static_folder) / "audio" / lang_code
    if not audio_dir.is_dir():
        return frozenset()
    numbers = set()
    for path in audio_dir.glob("*.mp3"):
        try:
            numbers.add(int(path.stem))
        except ValueError:
            continue
    return frozenset(numbers)


def _listening_deck(lang_code):
    """(system, playable_numbers) for a Listening drill in this language.

    Audio is per language, not per numeral system: a system without MP3s
    (traditional Welsh) listens on the default deck instead, and the system is
    returned alongside the deck so callers seed the session with the one the
    deck actually came from. The deck here is the listening one, with the
    numbers recorded beyond the drill deck (languages/listening.py).
    `playable_numbers` is empty when none of its MP3s is on disk.
    """
    system = _audio_number_system(lang_code)
    numbers = get_listening_numbers(lang_code, system)
    return system, _playable_audio_numbers(lang_code, numbers)


@app.route("/<lang_code>/listening")
def listen_modes(lang_code):
    """Listening config screen: the magnitude dial, Start, and Share a quiz.

    The counterpart of /<lang>/numbers. Before this, the menu tile dropped
    straight into a drill, so a listening round could be neither configured
    nor shared. Sharing is a friend challenge now, as on the number screen;
    links made by the share-link builder that was here before (?range=,
    ?magnitude=) still start the drill they describe.
    """
    if not is_language_ready(lang_code):
        flash(get_text("flash_invalid_language"), "error")
        return redirect(url_for("index"))

    if lang_code not in get_languages_with_audio_mode():
        flash(get_text("flash_audio_missing"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    session["learn_language"] = lang_code

    try:
        _, playable = _listening_deck(lang_code)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("index"))

    if not playable:
        flash(get_text("flash_audio_missing"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    # A shared link renders the drill itself instead of this page.
    if _has_preset_params(LISTEN_PRESET_PARAM_KEYS):
        return _start_listen_preset_drill(lang_code, playable)

    return render_template(
        "listening.html",
        lang_code=lang_code,
        get_text=get_text,
        has_learn_materials=lang_code in get_languages_with_learn_materials(),
        magnitude_level=session.get("magnitude_level", 1),
        show_magnitude=quiz_logic.spans_multiple_magnitudes(playable),
        reference_links=_reference_links(lang_code),
    )


def _start_listen_preset_drill(lang_code, playable):
    """Render the listening drill described by the query params, in this response.

    The listening twin of `_start_preset_drill()`: not a redirect, so a student
    lands in the drill from one cold GET and the parameterised URL carries its
    own canonical/noindex tags.
    """
    notice_keys = []

    num_range, range_notice = _parse_range(request.args.get("range"), playable)
    if range_notice:
        notice_keys.append(range_notice)

    magnitude_level, magnitude_notice = _parse_magnitude(request.args.get("magnitude"))
    if magnitude_notice:
        notice_keys.append(magnitude_notice)

    _seed_quiz_session(
        lang_code,
        "audio",
        magnitude_level,
        num_range,
        system=_audio_number_system(lang_code),
        source=quiz_stats.SOURCE_LINK,
    )

    g.preset_notices = [get_text(key, learn_language=lang_code) for key in notice_keys]
    g.no_store = True

    return listen_quiz(lang_code)


@app.route("/<lang_code>/listen/start", methods=["POST"])
def listen_start(lang_code):
    """Initialize a new Listening session."""
    if (
        not is_language_ready(lang_code)
        or lang_code not in get_languages_with_audio_mode()
    ):
        flash(get_text("flash_invalid_language"), "error")
        return redirect(url_for("index"))

    magnitude_level, _ = _parse_magnitude(request.form.get("magnitude_level"))

    try:
        system, playable = _listening_deck(lang_code)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    # Try again after a quiz started from a shared link (?range=) keeps its range.
    num_range, _ = _parse_range(request.form.get("range"), playable)

    _seed_quiz_session(lang_code, "audio", magnitude_level, num_range, system=system)

    return redirect(url_for("listen_quiz", lang_code=lang_code))


@app.route("/<lang_code>/listen", methods=["GET", "POST"])
def listen_quiz(lang_code):
    """Listening quiz: play a number, user types the digits."""
    if (
        not is_language_ready(lang_code)
        or lang_code not in get_languages_with_audio_mode()
    ):
        return redirect(url_for("index"))

    # No running listening round on this language: send the learner to the
    # screen that starts one, not to the language menu.
    if session.get("learn_language") != lang_code or session.get("mode") != "audio":
        return redirect(url_for("listen_modes", lang_code=lang_code))

    try:
        numbers = _session_numbers(lang_code, listening=True)
    except ValueError:
        flash(get_text("flash_language_load_error"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    playable_numbers = _playable_audio_numbers(lang_code, numbers)
    if not playable_numbers:
        flash(get_text("flash_audio_missing"), "error")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    if request.method == "POST":
        if "reveal" in request.form:
            _count_revealed_question()
            return redirect(url_for("listen_quiz", lang_code=lang_code))

        if "next" in request.form:
            session["current_revealed"] = False
            session.pop("current_number", None)
            session.pop("correct_answer", None)
            if session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ:
                return _results_redirect(lang_code)
            return redirect(url_for("listen_quiz", lang_code=lang_code))

        # A revealed question has already counted as a wrong answer; only
        # `next` moves on. An answer from a page left open before the reveal
        # (Back) would count it a second time.
        if session.get("current_revealed"):
            return redirect(url_for("listen_quiz", lang_code=lang_code))

        raw_answer = request.form.get("answer", "")
        digits = re.sub(r"\D", "", raw_answer)
        current_number = session.get("current_number")
        correct_word = session.get("correct_answer")

        if digits and current_number is not None:
            if int(digits) == current_number:
                session["score"] = session.get("score", 0) + 1
                flash(
                    get_text("flash_correct").format(
                        get_feedback_expression(lang_code)
                    ),
                    "success",
                )
            else:
                flash(
                    get_text("flash_incorrect_audio").format(
                        current_number, correct_word or ""
                    ),
                    "error",
                )
            _count_answer()

        session.pop("current_number", None)
        session.pop("correct_answer", None)
        session["current_revealed"] = False

        if session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ:
            return _results_redirect(lang_code)

        return redirect(url_for("listen_quiz", lang_code=lang_code))

    # End the quiz only once no question is still mounted. After a reveal the
    # current question stays in the session (with total already incremented) so
    # it must still render; the "next" POST is what clears it and ends the round.
    if (
        "current_number" not in session
        and session.get("total_questions", 0) >= QUESTIONS_PER_QUIZ
    ):
        return redirect(url_for("results", lang_code=lang_code))

    if "current_number" in session and "correct_answer" in session:
        number = session["current_number"]
        correct_answer = session["correct_answer"]
    else:
        number, correct_answer = _next_question(lang_code, playable_numbers)
        session["current_number"] = number
        session["correct_answer"] = correct_answer
        if "asked_numbers" not in session:
            session["asked_numbers"] = []
        session["asked_numbers"].append(number)

    audio_url = url_for("static", filename=f"audio/{lang_code}/{number}.mp3")
    revealed = bool(session.get("current_revealed"))

    return render_template(
        "quiz_listen.html",
        number=number,
        correct_answer=correct_answer,
        audio_url=audio_url,
        revealed=revealed,
        score=session.get("score", 0),
        total=session.get("total_questions", 0),
        max_questions=QUESTIONS_PER_QUIZ,
        lang_code=lang_code,
        get_text=get_text,
        notes=_notes_for(lang_code, number, "revealed" if revealed else "prompt"),
    )


def _start_preset_drill(lang_code, numbers):
    """Render the drill described by the query params, in this response.

    Deliberately not a redirect: the student must land in the configured quiz
    from one cold GET, and the parameterised URL itself has to carry the
    canonical/noindex tags. The quiz's own forms post to the real quiz route,
    so from question 2 the drill runs on its canonical URL.
    """
    mode, magnitude_level, num_range, system, notices = _parse_preset(
        lang_code, numbers
    )
    _seed_quiz_session(
        lang_code,
        mode,
        magnitude_level,
        num_range,
        system,
        source=quiz_stats.SOURCE_LINK,
    )

    g.preset_notices = notices
    g.no_store = True

    views = {
        "easy": quiz_easy,
        "advanced": quiz_advanced,
        "hardcore": quiz_hardcore,
        "audio": listen_quiz,
    }
    return views[mode](lang_code)


@app.route("/<lang_code>/results")
def results(lang_code):
    """Display final quiz results."""
    # Validate language
    if not is_language_ready(lang_code) or session.get("learn_language") != lang_code:
        return redirect(url_for("index"))

    # A friend challenge ends on its own page, with a link to send back. Both
    # the last answer (through _results_redirect) and the Exit button land here.
    if session.get("challenge"):
        return _finish_challenge()

    score = session.get("score", 0)
    attempted = session.get("total_questions", 0)
    max_questions = QUESTIONS_PER_QUIZ

    score_ratio = (score / max_questions) if max_questions > 0 else 0
    percentage = score_ratio * 100

    mode = session.get("mode", "easy")
    speed_limits = {
        "easy": SPEED_BONUS_TIME_EASY,
        "advanced": SPEED_BONUS_TIME_ADVANCED,
        "hardcore": SPEED_BONUS_TIME_HARDCORE,
        "audio": SPEED_BONUS_TIME_ADVANCED,
    }
    quiz_start_time = session.get("quiz_start_time")
    elapsed = time.time() - quiz_start_time if quiz_start_time else None
    speed_limit = speed_limits.get(mode, SPEED_BONUS_TIME_EASY)
    is_speed_bonus = elapsed is not None and elapsed < speed_limit and percentage > 80

    show_splash = session.pop("show_speed_splash", False)
    show_perfect_splash = session.pop("show_perfect_splash", False)

    has_learn_materials = lang_code in get_languages_with_learn_materials()

    # "Back to overview" returns to the screen the round was configured on:
    # the listening overview for a listening round, the number-practice config
    # screen for every other mode.
    if mode == "audio" and lang_code in get_languages_with_audio_mode():
        back_overview_url = url_for("listen_modes", lang_code=lang_code)
    else:
        back_overview_url = url_for("number_modes", lang_code=lang_code)

    return render_template(
        "results.html",
        score=score,
        attempted=attempted,
        max_questions=max_questions,
        score_ratio=score_ratio,
        percentage=percentage,
        lang_code=lang_code,
        has_learn_materials=has_learn_materials,
        back_overview_url=back_overview_url,
        # Carried into the "try again" form so a repeat of a shared drill keeps
        # the range it was configured with.
        retry_range=(
            "-".join(str(n) for n in session.get("number_range"))
            if session.get("number_range")
            else ""
        ),
        is_speed_bonus=is_speed_bonus,
        show_splash=show_splash,
        show_perfect_splash=show_perfect_splash,
        get_text=get_text,
        # The round is over, so every note about the numbers it asked is safe
        # to show — and this is the one surface easy mode ever reaches, since
        # it has no reveal step.
        notes=_notes_for(lang_code, session.get("asked_numbers") or [], "revealed"),
        # "Challenge friends" under Try again: send this round to a friend.
        drill_challenge=_drill_challenge_view(lang_code),
    )


@app.route("/restart", methods=["POST"])
def restart():
    """Restart the quiz."""
    ui_language = session.get("language", DEFAULT_UI_LANGUAGE)
    saved_user = session.get("user")
    # Who this person is, like the login: the challenges they made and played,
    # their name, and the value their scores are kept under, without which
    # playing a challenge again would put a second score on its board.
    saved_challenge_me = session.get("challenge_me")
    session.clear()
    session["language"] = ui_language
    if saved_user is not None:
        session["user"] = saved_user
    if saved_challenge_me is not None:
        session["challenge_me"] = saved_challenge_me
    return redirect(url_for("index"))


# ===== Friend challenges =====
# Someone picks a language and a kind of round and sends the link. Whoever
# opens it plays the same ten questions, and their score goes on the
# challenge's scoreboard, which every copy of the link shows. The round is in
# the signed token (challenge.py), which never changes and carries no scores;
# the scores are ChallengeResult rows under its seed, one per player, deleted
# CHALLENGE_SCORE_DAYS after they were played (the privacy policy says so).
# A numbers round runs on the ordinary quiz routes, which take their numbers
# from session["challenge"] via _next_question(); a verb round on the
# conjugation drill's.

# What GoatCounter is told a challenge page is called. Its own path and its
# title ("Alex scored 8/10…") carry the players' names, which have no business
# in an analytics dashboard.
CHALLENGE_ANALYTICS_PATH = "/challenge/link"
CHALLENGE_ANALYTICS_TITLE = "Challenge"


def _challenge_listening_deck(lang_code):
    """(system, playable numbers) for a listening challenge in this language.

    The default system's recorded numbers, those beyond the drill deck
    included. Not _listening_deck(): that follows, and writes, the session's
    numeral system, and a challenge must neither depend on one player's
    settings nor change them.
    """
    system = get_default_number_system(lang_code)
    if lang_code not in get_languages_with_audio_mode() or not _system_has_audio(
        lang_code, system
    ):
        return system, {}
    return system, _playable_audio_numbers(
        lang_code, get_listening_numbers(lang_code, system)
    )


def _challenge_has_listening(lang_code):
    """Whether this language has enough recorded numbers for a listening round."""
    try:
        _, playable = _challenge_listening_deck(lang_code)
    except ValueError:
        return False
    return len(playable) >= QUESTIONS_PER_QUIZ


def _challenge_languages():
    """{code: {name, flag, listening, conj, verbs}} for every language a challenge can use.

    `conj` says whether the language has verb practice at all, and `verbs` how
    many verbs the person viewing has in it (None when nobody is logged in): a
    verb challenge is made from the creator's own list.
    """
    conj_langs = set(get_languages_with_conjugation())
    verb_counts = None
    if "user" in session:
        verb_counts = dict(
            db.session.query(VerbCard.lang, db.func.count(VerbCard.id))
            .filter_by(user_sub=_current_user_sub())
            .group_by(VerbCard.lang)
            .all()
        )
    languages = {}
    for code, info in AVAILABLE_LANGUAGES.items():
        if not info.get("ready"):
            continue
        conj = code in conj_langs
        languages[code] = {
            "name": get_text(f"lang_{code}_name"),
            "flag": info.get("flag", ""),
            "listening": _challenge_has_listening(code),
            "conj": conj,
            "verbs": verb_counts.get(code, 0)
            if conj and verb_counts is not None
            else None,
        }
    return languages


def _challenge_deck(ch):
    """(system, deck) a challenge draws from, or (None, None) if it can't run now.

    The default numeral system, or the one a round sent after it was played
    names, or the listening deck: a challenge is the same round for everyone,
    so it can't depend on one player's settings. A system that isn't ready any
    more makes the link a friendly 404 rather than a round in another system.
    """
    if ch is None or ch.is_verbs or not is_language_ready(ch.lang):
        return None, None
    try:
        if ch.mode == "audio":
            system, deck = _challenge_listening_deck(ch.lang)
        else:
            system = resolve_number_system(ch.lang, ch.system or None)
            if ch.system and system != ch.system:
                return None, None
            deck = get_language_numbers(ch.lang, system)
    except ValueError:
        return None, None
    if len(deck) < QUESTIONS_PER_QUIZ:
        return None, None
    return system, deck


def _challenge_playable(ch):
    """Whether a decoded challenge (or None) can be played right now."""
    if ch is not None and ch.is_verbs:
        return _verb_challenge_plan(ch) is not None
    return _challenge_deck(ch)[1] is not None


def _challenge_type_label(ch):
    if ch.mode == "audio":
        return get_text("challenge_type_listening")
    kind = "challenge_type_verbs" if ch.is_verbs else "challenge_type_numbers"
    if ch.system:
        # Traditional Welsh is a different round from decimal Welsh: say so.
        system = _number_system_label(ch.lang, ch.system)
        return f"{get_text(kind)} · {system} · {get_text('mode_' + ch.mode)}"
    return f"{get_text(kind)} · {get_text('mode_' + ch.mode)}"


# ----- Verb challenges -----
# The creator's verbs travel in the token; the round runs on the conjugation
# drill's routes (session["conjugate_practice"] with a "challenge" entry), which
# take each question from _verb_challenge_plan() instead of the player's list.


def _verb_challenge_persons(lang_code, include_optional):
    """The person slots a verb challenge asks: all but the optional one, unless included."""
    optional = conj_optional_person_index(lang_code)
    return [
        p["index"]
        for p in conj_persons(lang_code)
        if p["index"] != optional or include_optional
    ]


def _verb_challenge_plan(ch):
    """A verb challenge's questions as (infinitive, tense, person), or None.

    None when it can't be played now: a language without verb practice, a
    tense or verb the pool no longer has, or fewer cells than a full round.
    Worked out again from the token on every question, like the numbers of a
    numbers challenge, so the session never holds the list.
    """
    if ch is None or not ch.is_verbs:
        return None
    if ch.lang not in get_languages_with_conjugation():
        return None
    pool = _conj_pool(ch.lang)
    known = conj_tense_keys(ch.lang)
    if any(t not in known for t in ch.tenses):
        return None
    if not all(pool.verb_exists(v) for v in ch.verbs):
        return None
    plan = challenge.draw_verb_questions(
        ch.verbs,
        ch.tenses,
        _verb_challenge_persons(ch.lang, ch.optional_person),
        lambda verb, tense, person: (
            _form_available(ch.lang, verb, tense, person) is not None
        ),
        ch.seed,
    )
    return plan if len(plan) >= QUESTIONS_PER_QUIZ else None


def _challenge_verb_choice(lang_code, tenses, persons):
    """Up to MAX_VERBS of the current user's verbs to build a challenge from.

    Only verbs that have something to ask in the chosen tenses. A list longer
    than a round is sampled the way Prioritized practice samples it, so the
    verbs a friend gets are the ones the creator is still working on: that is
    the learning progress a verb challenge shares. Returned in alphabetical
    order, which is how the challenge page lists them.
    """
    pool = _conj_pool(lang_code)
    candidates, seen = [], set()
    for verb in _user_verbs(lang_code):
        infinitive = _normalize_infinitive(verb.infinitive, lang_code)
        if infinitive in seen or not pool.verb_exists(infinitive):
            continue
        if not any(
            _form_available(lang_code, infinitive, tense, person) is not None
            for tense in tenses
            for person in persons
        ):
            continue
        seen.add(infinitive)
        candidates.append((verb, infinitive))
    picked = []
    while candidates and len(picked) < challenge.MAX_VERBS:
        chosen = _pick_weighted_card([verb for verb, _ in candidates])
        index = next(i for i, (verb, _) in enumerate(candidates) if verb is chosen)
        picked.append(candidates.pop(index)[1])
    return sorted(picked)


def _new_verb_challenge(lang_code, name):
    """The verb challenge the create form asked for, or a redirect saying why not.

    Errors go back to the create form with verbs selected rather than falling
    back to a numbers round: what's missing (a login, verbs, a tense) is
    something only the creator can supply.
    """
    back = redirect(url_for("challenge_new", lang=lang_code, kind=challenge.KIND_VERBS))
    if lang_code not in get_languages_with_conjugation():
        flash(get_text("challenge_flash_verbs_unavailable"), "error")
        return back
    if "user" not in session:
        flash(get_text("challenge_flash_verbs_login"), "info")
        return back
    # The create form names each language's checklist apart (Spanish and
    # Italian share "indicativo/presente"); the conjugate page and a rematch
    # send plain `tenses`. Kept in the language's own order.
    asked = set(
        request.form.getlist(f"tenses_{lang_code}") or request.form.getlist("tenses")
    )
    tenses = [t["key"] for t in conj_tenses(lang_code) if t["key"] in asked]
    if not tenses:
        flash(get_text("conjugate_flash_need_tenses"), "info")
        return back
    optional = conj_optional_person_index(lang_code) is not None and (
        request.form.get(f"include_vosotros_{lang_code}")
        or request.form.get("include_vosotros")
    ) in ("1", "true", "on")
    mode = request.form.get("difficulty")
    if mode not in challenge.VERB_MODES:
        mode = challenge.DEFAULT_VERB_MODE
    persons = _verb_challenge_persons(lang_code, optional)
    verbs = _challenge_verb_choice(lang_code, tenses, persons)
    if not verbs:
        flash(get_text("challenge_flash_verbs_none"), "info")
        return back
    ch = challenge.Challenge(
        lang_code,
        mode,
        challenge.new_seed(),
        host=name,
        verbs=tuple(verbs),
        tenses=tuple(tenses),
        optional_person=optional,
    )
    if _verb_challenge_plan(ch) is None:
        flash(
            get_text("challenge_flash_verbs_too_few").format(QUESTIONS_PER_QUIZ), "info"
        )
        return back
    return ch


def _verb_challenge_view(ch):
    """What the challenge page shows of a verb challenge: its verbs and tenses.

    Each verb says whether the viewer already has it, so the ones they lack
    can be added to their own list from here.
    """
    owned = set()
    logged_in = "user" in session
    if logged_in:
        owned = {_normalize_infinitive(v.infinitive) for v in _user_verbs(ch.lang)}
    ui_lang = session.get("language", DEFAULT_UI_LANGUAGE)
    verbs = [
        {
            "infinitive": verb,
            "label": conj_citation_form(ch.lang, verb),
            "owned": _normalize_infinitive(verb) in owned,
        }
        for verb in ch.verbs
    ]
    return {
        "verbs": verbs,
        "tenses": [tense_label(ch.lang, t, ui_lang) for t in ch.tenses],
        "logged_in": logged_in,
        "missing": sum(1 for v in verbs if not v["owned"]),
    }


# A number drill's place in its round, which goes with a challenge's round.
_CHALLENGE_ROUND_KEYS = (
    "mode",
    "current_number",
    "correct_answer",
    "current_options",
    "current_revealed",
    "show_perfect_splash",
    "show_speed_splash",
)


def _drop_numbers_challenge():
    """End a numbers challenge without scoring it, with its quiz state.

    For a verb challenge starting over one left unfinished. The player's own
    settings (language, numeral system, dial) stay, as a challenge never
    changes them.
    """
    if session.pop("challenge", None) is None:
        return
    for key in _CHALLENGE_ROUND_KEYS + (
        "score",
        "total_questions",
        "asked_numbers",
        "answered_numbers",
        "quiz_seconds",
        "drill_system",
        "number_range",
        "quiz_start_time",
        "quiz_run",
        "quiz_source",
    ):
        session.pop(key, None)


def _finish_challenge():
    """Put the player's score on the challenge and show them the link to send.

    Called from results() when the round is over, or cut short with Exit. The
    quiz state goes, so Back can't resume a round whose score is already out.
    """
    running = session.pop("challenge", None) or {}
    for key in _CHALLENGE_ROUND_KEYS:
        session.pop(key, None)
    if not session.get("total_questions"):
        return _unplayed_challenge_redirect(running)
    return _challenge_result_redirect(
        running,
        session.get("score", 0),
        session.get("quiz_start_time"),
    )


def _finish_verb_challenge(state):
    """The verb-challenge twin of _finish_challenge(), from the drill's results route.

    The drill's state goes, so Back can't resume a round whose score is out.
    """
    session.pop("conjugate_practice", None)
    running = state.get("challenge") or {}
    if not state.get("total"):
        return _unplayed_challenge_redirect(running)
    # Hints are off in a challenge, so the score is whole; int() is a guard.
    return _challenge_result_redirect(
        running, int(state.get("score", 0)), state.get("started_at")
    )


def _unplayed_challenge_redirect(running):
    """Exit before the first answer: back to the challenge, with nothing scored.

    Nothing was played, so a 0/10 would be a score nobody earned, on the
    scoreboard for everyone, and would mark the challenge played. Back to the
    page the round was started from, the sender's or the link, as if it had
    never begun.
    """
    token = running.get("token")
    if not token:
        return redirect(url_for("challenge_new"))
    endpoint = "challenge_sender_page" if running.get("sender") else "challenge_page"
    return redirect(url_for(endpoint, token=token))


def _challenge_score_cutoff():
    """Scores played before this are past CHALLENGE_SCORE_DAYS: gone.

    Naive UTC, as the column is stored and as quiz_stats compares, so the
    comparison means the same on SQLite and Postgres.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now - timedelta(days=CHALLENGE_SCORE_DAYS)


# A scoreboard's order: best score first, the faster time breaking a tie, and
# equal ones in the order they were played (challenge.ranked() sorts the same).
_CHALLENGE_BOARD_ORDER = (
    ChallengeResult.score.desc(),
    ChallengeResult.seconds.asc(),
    ChallengeResult.id.asc(),
)


def _challenge_board(seed, mine=None):
    """A challenge's scoreboard rows, and how many scores it holds.

    The best SCOREBOARD_ROWS, plus the viewer's own (`mine`, its id) wherever
    it ranks. Read on every view of every challenge page, so a link shows the
    scores of everyone who played it, from whichever copy, whenever that copy
    was made. The database sorts, limits and counts, so a page reads a dozen
    rows however many the board holds. Rows past the retention period are
    left out even before they are deleted.
    """
    current = ChallengeResult.query.filter(
        ChallengeResult.seed == seed,
        ChallengeResult.created_at >= _challenge_score_cutoff(),
    )
    top = current.order_by(*_CHALLENGE_BOARD_ORDER).limit(challenge.SCOREBOARD_ROWS)
    top = top.all()
    # Every score ranked above one of these is also among them, so their ranks
    # (ties shared) come out right from this list alone.
    rows = challenge.ranked(top, mine=mine)
    if len(top) < challenge.SCOREBOARD_ROWS:
        total = len(top)
    else:
        total = current.count()
    if mine is not None and not any(row["mine"] for row in rows):
        own = current.filter(ChallengeResult.id == mine).first()
        if own is not None:
            ahead = current.filter(
                or_(
                    ChallengeResult.score > own.score,
                    and_(
                        ChallengeResult.score == own.score,
                        ChallengeResult.seconds < own.seconds,
                    ),
                )
            ).count()
            rows.append(challenge.board_row(own, ahead + 1, mine=True))
    return rows, total


def purge_expired_challenge_scores():
    """Delete every challenge score older than CHALLENGE_SCORE_DAYS; return how many.

    Challenge data is meant to be ephemeral, and the privacy policy says scores
    are deleted after that many days. Three things keep that true, so none of
    them has to be perfect: no page shows an older score (_challenge_board()),
    every new score deletes the old ones on its way in, and requests to the
    site run this at most once an hour per process (see below), so deletion
    doesn't wait for anyone to play a challenge. `flask challenge-purge` runs
    it by hand, or from a scheduler.
    """
    deleted = ChallengeResult.query.filter(
        ChallengeResult.created_at < _challenge_score_cutoff()
    ).delete(synchronize_session=False)
    db.session.commit()
    return deleted


# When this process last purged expired scores (time.monotonic()), and how
# often it may: a tenth of a second's work, so an hour's delay costs nothing
# against a thirty-day promise.
_last_challenge_purge = None
CHALLENGE_PURGE_INTERVAL = 3600


@app.before_request
def purge_challenge_scores_now_and_then():
    """Run purge_expired_challenge_scores() at most once an hour per process.

    Any page request will do, so expired scores go even when nobody plays a
    challenge for a month. Not a static file's: a stylesheet shouldn't wait on
    the database, and every page brings a request of its own. A failure is
    logged and the request goes on: a late purge must never cost someone the
    page they asked for.
    """
    global _last_challenge_purge
    if request.endpoint == "static":
        return
    now = time.monotonic()
    interval = app.config.get("CHALLENGE_PURGE_INTERVAL", CHALLENGE_PURGE_INTERVAL)
    if _last_challenge_purge is not None and now - _last_challenge_purge < interval:
        return
    _last_challenge_purge = now
    try:
        purge_expired_challenge_scores()
    except Exception:
        db.session.rollback()
        app.logger.exception("Purging expired challenge scores failed")


@app.cli.command("challenge-purge")
def challenge_purge_command():
    """Delete friend-challenge scores older than CHALLENGE_SCORE_DAYS."""
    deleted = purge_expired_challenge_scores()
    click.echo(
        f"Deleted {deleted} challenge score(s) older than {CHALLENGE_SCORE_DAYS} days."
    )


def _challenge_player(me, seed, name):
    """The key of one player's row on one challenge's board (ChallengeResult.player).

    A hash of the random value this browser's session keeps (`me["player"]`),
    the seed and the name played under, so the same person under the same
    name always lands on the same row, and on a different one on every other
    challenge. Two people taking turns on one phone, each under their own
    name, keep a row each. A private window starts afresh; this keeps a board
    from filling up with one player's every round, not from being cheated.
    """
    raw = f"{me.get('player', '')}\0{seed}\0{challenge.clean_name(name).casefold()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _note_challenge_player(me, run=None):
    """Give the session's challenge memory its random value, once.

    With `run` (a finished drill's usage-count token) it is derived from that
    instead of drawn: two requests racing to send the same drill, before
    either has put a value in the session, then agree on it, and so on the
    sender's one row (results_challenge()).
    """
    if not me.get("player"):
        me["player"] = (
            challenge.derived_token(app.secret_key, f"drill-player:{run}")
            if run
            else secrets.token_urlsafe(12)
        )


def _record_challenge_score(seed, player, name, score, seconds):
    """Put one finished round on the challenge's board; return its row's id.

    One row per player (see _challenge_player()): playing again replaces
    their earlier score only when the new one is better, a higher score or
    the same in less time, and a last answer submitted twice (both requests
    still see the round running) finds the row the first one made. A new
    player on a full board pushes out the lowest of the others, so a board
    holds at most CHALLENGE_MAX_SCORES. Expired rows go at the same time.
    """
    name = challenge.clean_name(name)
    score = min(max(int(score), 0), QUESTIONS_PER_QUIZ)
    seconds = min(max(int(seconds), 0), challenge.MAX_SECONDS)
    ChallengeResult.query.filter(
        ChallengeResult.created_at < _challenge_score_cutoff()
    ).delete(synchronize_session=False)
    row = ChallengeResult.query.filter_by(seed=seed, player=player).first()
    if row is None:
        row = ChallengeResult(
            seed=seed, player=player, name=name, score=score, seconds=seconds
        )
        db.session.add(row)
        try:
            db.session.commit()
        except IntegrityError:
            # The same round, a moment earlier: its row is this player's.
            db.session.rollback()
            row = ChallengeResult.query.filter_by(seed=seed, player=player).one()
        else:
            _trim_challenge_board(seed, keep=row.id)
            return row.id
    if (score, -seconds) > (row.score, -row.seconds):
        row.name = name
        row.score = score
        row.seconds = seconds
        # Kept for CHALLENGE_SCORE_DAYS from when this score was played.
        row.created_at = datetime.now(timezone.utc)
    db.session.commit()
    return row.id


def _trim_challenge_board(seed, keep):
    """Past CHALLENGE_MAX_SCORES, delete the lowest of a board's scores but `keep`.

    `keep` is the score just played, which stays even when it is the lowest:
    its player is about to see their rank.
    """
    extra = [
        row_id
        for (row_id,) in db.session.query(ChallengeResult.id)
        .filter(ChallengeResult.seed == seed, ChallengeResult.id != keep)
        .order_by(*_CHALLENGE_BOARD_ORDER)
        .offset(CHALLENGE_MAX_SCORES - 1)
    ]
    if extra:
        ChallengeResult.query.filter(ChallengeResult.id.in_(extra)).delete(
            synchronize_session=False
        )
        db.session.commit()


def _challenge_result_redirect(running, score, started):
    """Store a finished player's score and send them to their result page.

    `running` is the round's session entry: the challenge's token, and whether
    this player started it as its sender (sending it out) or from the link
    (sending it back). The token isn't changed: the score goes on the
    challenge's scoreboard, which every copy of the link shows.
    """
    token = running.get("token")
    ch = challenge.Challenge.decode(token, app.secret_key)
    if ch is None:
        # The secret key changed mid-round, so the token no longer checks out.
        flash(get_text("challenge_invalid_title"), "error")
        return redirect(url_for("challenge_new"))

    seconds = int(time.time() - started) if started else challenge.MAX_SECONDS
    # The name the round was started under, not whatever challenge_me holds
    # now: making another challenge mid-round replaces that one, and the
    # player key is hashed from the name. A round begun before the name was
    # kept with it falls back to challenge_me's.
    if "name" in running:
        name = running["name"]
    else:
        name = (session.get("challenge_me") or {}).get("name", "")
    return _store_challenge_result(
        ch, token, name, score, seconds, bool(running.get("sender"))
    )


def _store_challenge_result(ch, token, name, score, seconds, sender):
    """Put a round's score on challenge `ch` and send its player to their result.

    The end of a challenge round (_challenge_result_redirect()), and of a
    drill sent as a challenge after it was played (results_challenge()).
    """
    score = min(max(int(score), 0), QUESTIONS_PER_QUIZ)
    seconds = min(max(int(seconds), 0), challenge.MAX_SECONDS)
    me = dict(session.get("challenge_me") or {})
    # Set when the round started; a round begun before that was so gets it now.
    _note_challenge_player(me)
    try:
        result_id = _record_challenge_score(
            ch.seed, _challenge_player(me, ch.seed, name), name, score, seconds
        )
    except Exception:
        # The round is over either way: the player sees their score, with a
        # line saying it isn't on the board, rather than an error page.
        db.session.rollback()
        app.logger.exception("Storing a challenge score failed")
        result_id = None
    session["challenge_me"] = challenge.remember_seed(me, "played", ch.seed)
    session["challenge_last"] = {
        "token": token,
        "sender": sender,
        "result": result_id,
        # This round's own score, which the board shows only when it is the
        # player's best (and only when it could be stored).
        "score": score,
        "seconds": seconds,
    }
    return redirect(url_for("challenge_result_page", token=token))


@app.route("/challenge", methods=["GET", "POST"])
def challenge_new():
    """Pick a language and a kind of round; POST mints the challenge."""
    languages = _challenge_languages()

    if request.method == "POST":
        lang_code = request.form.get("lang", "")
        if lang_code not in languages:
            flash(get_text("challenge_flash_pick_language"), "error")
            return redirect(url_for("challenge_new"))

        # A form without a name field (the conjugate page's "Challenge a
        # friend") takes what the field would have shown: the name this person
        # gave last time, or their login's first name. It lands on the
        # challenge's page, which shows that name before anything is sent.
        if "name" in request.form:
            name = challenge.clean_name(request.form.get("name"))
        else:
            name = _challenge_name_default()[0]

        kind = request.form.get("kind", challenge.KIND_NUMBERS)
        if kind not in challenge.KINDS:
            kind = challenge.KIND_NUMBERS
        if kind == challenge.KIND_VERBS:
            ch = _new_verb_challenge(lang_code, name)
            if not isinstance(ch, challenge.Challenge):
                return ch
            return _mint_challenge(ch, name)

        has_listening = languages[lang_code]["listening"]
        if kind == challenge.KIND_SURPRISE:
            # challenge.js makes the pick itself when Start is pressed, so that
            # it knows whether the round needs the listening page's autoplay
            # path; without JS, or for Share, it is made here.
            picked = request.form.get("surprise_pick")
            if picked not in (challenge.KIND_NUMBERS, challenge.KIND_LISTENING):
                picked = secrets.choice(
                    (challenge.KIND_NUMBERS, challenge.KIND_LISTENING)
                )
            kind = picked if has_listening else challenge.KIND_NUMBERS
        elif kind == challenge.KIND_LISTENING and not has_listening:
            flash(get_text("challenge_flash_no_listening"), "info")
            kind = challenge.KIND_NUMBERS

        system = ""
        if kind == challenge.KIND_LISTENING:
            mode = "audio"
        else:
            mode = request.form.get("difficulty")
            if mode not in challenge.NUMBER_MODES:
                mode = challenge.DEFAULT_NUMBER_MODE
            # Traditional Welsh is another round than decimal Welsh. Only the
            # chosen language's list counts, and only a ready system that
            # isn't the default goes on the token; Listening is never per
            # system (its recordings are per number).
            asked = request.form.get(f"system_{lang_code}")
            if (
                asked
                and asked != get_default_number_system(lang_code)
                and resolve_number_system(lang_code, asked) == asked
            ):
                system = asked

        ch = challenge.Challenge(
            lang_code, mode, challenge.new_seed(), host=name, system=system
        )
        return _mint_challenge(ch, name)

    # A language named in the URL ("New challenge" on a French challenge's
    # page) beats the defaults the browser remembers; one taken from the
    # session doesn't. challenge.js reads the difference from the form. The
    # same goes for a kind ("Challenge friends" links ask for verbs). With
    # none asked for, and nothing remembered in the browser, it's Surprise me.
    lang_explicit = request.args.get("lang") in languages
    selected = request.args.get("lang") or session.get("learn_language")
    if selected not in languages:
        selected = "es" if "es" in languages else next(iter(languages))
    kind_explicit = request.args.get("kind") in challenge.KINDS
    selected_kind = request.args.get("kind") if kind_explicit else None
    if selected_kind == challenge.KIND_VERBS and not languages[selected]["verbs"]:
        selected_kind = None
    if (
        selected_kind == challenge.KIND_LISTENING
        and not languages[selected]["listening"]
    ):
        selected_kind = None
    # A difficulty, and for verbs the tenses, likewise: "New challenge" on a
    # challenge's page (_new_challenge_url()) asks for the same kind of round
    # again, which the form then shows ready to Start or Share.
    selected_difficulty = request.args.get("difficulty")
    difficulty_explicit = selected_difficulty in challenge.NUMBER_MODES
    if not difficulty_explicit:
        selected_difficulty = challenge.DEFAULT_NUMBER_MODE
    elif selected_kind == challenge.KIND_VERBS and selected_difficulty == "easy":
        selected_difficulty = challenge.DEFAULT_NUMBER_MODE
    asked_tenses = set(request.args.getlist("tenses"))
    tenses_explicit = selected_kind == challenge.KIND_VERBS and any(
        t["key"] in asked_tenses for t in conj_tenses(selected)
    )
    ui_lang = session.get("language", DEFAULT_UI_LANGUAGE)
    name, name_suggested = _challenge_name_default()
    verb_settings = {
        code: {
            "tenses": [
                {
                    "key": t["key"],
                    "label": tense_label(code, t["key"], ui_lang),
                    "checked": (
                        t["key"] in asked_tenses
                        if tenses_explicit and code == selected
                        else t.get("default_on", False)
                    ),
                }
                for t in conj_tenses(code)
            ],
            "has_optional": conj_optional_person_index(code) is not None,
            "optional_on": (
                tenses_explicit
                and code == selected
                and request.args.get("vosotros") == "1"
            ),
            "conjugate_url": url_for("conjugate", lang_code=code),
        }
        for code in languages
        if languages[code]["conj"]
    }
    # The numeral system, for each language with two ready ones (Welsh). The
    # config screen's "Share a quiz" asks for the one it is set to
    # (`?system=`), as does "New challenge" after a round in it; otherwise
    # it is the system this person drills in.
    asked_system = request.args.get("system")
    system_explicit = bool(asked_system) and (
        resolve_number_system(selected, asked_system) == asked_system
    )
    system_settings = {}
    for code in languages:
        ready = get_ready_number_systems(code)
        if len(ready) < 2:
            continue
        chosen = resolve_number_system(
            code,
            asked_system
            if system_explicit and code == selected
            else session.get("number_system"),
        )
        system_settings[code] = {
            "default": get_default_number_system(code),
            "options": [
                {
                    "key": system["key"],
                    "label": _number_system_label(code, system["key"]),
                    "checked": system["key"] == chosen,
                }
                for system in ready
            ],
        }
    selected_system = next(
        (
            option
            for option in system_settings.get(selected, {}).get("options", [])
            if option["checked"]
            and option["key"] != system_settings[selected]["default"]
        ),
        None,
    )
    return render_template(
        "challenge_new.html",
        languages=languages,
        selected_lang=selected,
        lang_explicit=lang_explicit,
        selected_kind=selected_kind or challenge.KIND_SURPRISE,
        kind_explicit=kind_explicit and selected_kind is not None,
        number_modes=challenge.NUMBER_MODES,
        selected_difficulty=selected_difficulty,
        difficulty_explicit=difficulty_explicit,
        tenses_explicit=tenses_explicit,
        verb_settings=verb_settings,
        system_settings=system_settings,
        system_explicit=selected if system_explicit else "",
        selected_system_label=selected_system["label"] if selected_system else "",
        logged_in="user" in session,
        login_url=url_for("challenge_login", next=_challenge_form_return()),
        name=name,
        name_suggested=name_suggested,
        login_name=_login_first_name(),
        name_max=challenge.NAME_MAX,
        questions=QUESTIONS_PER_QUIZ,
        get_text=get_text,
    )


def _login_first_name():
    """The first name of whoever is logged in, or "" when there is none to use.

    `given_name` where the identity provider sends one (Google does), else the
    first word of `name`. A login by email and password has the address as its
    name, and an address is not a name to put on a link someone else opens.
    """
    user = session.get("user") or {}
    given = user.get("given_name")
    if isinstance(given, str) and given.strip() and "@" not in given:
        return challenge.clean_name(given)
    name = user.get("name")
    if isinstance(name, str) and name.strip() and "@" not in name:
        return challenge.clean_name(name.split()[0])
    return ""


def _challenge_name_default():
    """What a challenge's name field starts with, and whether it is a guess.

    The name this person gave last; failing that, the first name from their
    login. The field shows it, so nothing goes on a link that wasn't on screen
    first. Someone who empties a field that showed a name is remembered as
    wanting none (`anonymous`), so the login's name isn't put back next time.

    A name that is the login's (`name_from_login`) goes with the login:
    logging out removes only `user`, and whoever uses the browser next, on a
    shared computer perhaps someone else, must not find it in the field.
    """
    me = session.get("challenge_me") or {}
    name = me.get("name", "")
    if name and me.get("name_from_login") and "user" not in session:
        name = ""
    if name or me.get("anonymous"):
        return name, False
    first = _login_first_name()
    return first, bool(first)


def _note_challenge_name(me, name):
    """Remember the name a form gave, and whether it emptied one it showed.

    `name_offered` is sent only by a name field that was rendered with a name
    in it, so a form with no field (or a hidden one) never marks anyone
    anonymous.
    """
    me["name"] = name
    if name and name == _login_first_name():
        me["name_from_login"] = True
    else:
        me.pop("name_from_login", None)
    if name:
        me.pop("anonymous", None)
    elif request.form.get("name_offered"):
        me["anonymous"] = True


def _mint_challenge(ch, name):
    """Remember a new challenge as this person's, then start it or show its page."""
    me = challenge.remember_seed(session.get("challenge_me"), "created", ch.seed)
    _note_challenge_name(me, name)
    session["challenge_me"] = me
    token = ch.encode(app.secret_key)

    # Start: straight into the round. The link to send comes with the
    # result, like it does after Start on the sender's page.
    if request.form.get("go") and _challenge_playable(ch):
        return _begin_challenge(ch, token, name, sender=True)
    # Share: the sender's page, with the link above its Start button this
    # once. In the session rather than the URL, which is the link being shared.
    if request.form.get("share"):
        session["challenge_share_first"] = ch.seed
    return redirect(url_for("challenge_sender_page", token=token), code=303)


def _challenge_invalid_page():
    return (
        render_template(
            "challenge.html",
            invalid=True,
            get_text=get_text,
            analytics_path=CHALLENGE_ANALYTICS_PATH,
            analytics_title=CHALLENGE_ANALYTICS_TITLE,
        ),
        404,
    )


@app.route("/challenge/<token>")
def challenge_page(token):
    """A challenge link: always the invitation, whoever opens it.

    The scores so far, a name and Start, for everyone, the person who made it
    or just played it included. What a page says about the person looking is
    at an address of its own, never the link: the sender's page
    (challenge_sender_page()) and their result (challenge_result_page()). So
    the link a page shows opens the page a friend will see.

    It reads the same to someone who has played it before, but for the button,
    which says Rematch: they have had the challenge already, and are most
    likely here because a friend sent their result back. Nothing could stop
    them playing again (a private window has no memory of it), and to the
    person who made the link, opening it is how they see what their friends
    will. Playing again keeps their better score (_record_challenge_score()).
    """
    ch = challenge.Challenge.decode(token, app.secret_key)
    if not _challenge_playable(ch):
        return _challenge_invalid_page()
    return _render_challenge(ch, token, "invite", False)


@app.route("/challenge/<token>/result")
def challenge_result_page(token):
    """A player's result: their score and rank, and the link to send.

    Where their last answer (or Exit) lands, and only for the session that
    played it, until another drill starts; anyone else, this address sent by
    mistake included, goes to the link. A finished number drill sent as a
    challenge keeps its result while its results page is there, whose button
    leads here, even after another challenge was played (_sent_drill_last()).
    It reads as sent or as received depending on where the round was started
    (`sender`).
    """
    ch = challenge.Challenge.decode(token, app.secret_key)
    if not _challenge_playable(ch):
        return _challenge_invalid_page()
    last = session.get("challenge_last")
    if not (isinstance(last, dict) and last.get("token") == token):
        last = _sent_drill_last(token)
    if last is None:
        return redirect(url_for("challenge_page", token=token))
    return _render_challenge(ch, token, "finished", bool(last.get("sender")), last)


@app.route("/challenge/<token>/share")
def challenge_sender_page(token):
    """The page of the person who made a challenge: its link, and Start.

    Reached from the create form (Share), a rematch, or the conjugate page's
    button, never from the link itself, which is what keeps the two apart.
    Anyone else, or its maker once they have played it, goes to the link:
    someone sent this address by mistake gets the invitation, not a page
    telling them their challenge is ready.
    """
    ch = challenge.Challenge.decode(token, app.secret_key)
    if not _challenge_playable(ch):
        return _challenge_invalid_page()
    me = session.get("challenge_me") or {}
    if ch.seed not in me.get("created", []) or ch.seed in me.get("played", []):
        return redirect(url_for("challenge_page", token=token))
    return _render_challenge(ch, token, "ready", True)


def _new_challenge_url(ch):
    """The create form, set to the same kind of round as `ch`.

    What "New challenge" opens: the same language, kind and difficulty (and
    numeral system, or for verbs, tenses), with Start and Share at the top,
    so playing the same kind of round again takes no more clicks than it
    would from a button that made one directly, and changing something takes
    no more either.
    """
    args = {"lang": ch.lang, "kind": ch.kind}
    if ch.mode != "audio":
        args["difficulty"] = ch.mode
    if ch.system:
        args["system"] = ch.system
    if ch.is_verbs:
        args["tenses"] = list(ch.tenses)
        if ch.optional_person:
            args["vosotros"] = "1"
    return url_for("challenge_new", **args)


def _render_challenge(ch, token, view, sender, last=None):
    """One of the three views of a challenge (see the top of challenge.html).

    `sender` is whether this person is the one sending the link out (they made
    the challenge, and played it from their own page) rather than the one who
    was sent it, which decides what the result page asks them to do; once
    someone else is on the board, a result is one to send back either way. `last`
    is the session's challenge_last, on a result page: this round's score and
    the id of the player's row on the board.
    """
    share_first = False
    if "challenge_share_first" in session:
        share_first = session.pop("challenge_share_first") == ch.seed
        share_first = share_first and view == "ready"

    last = last or {}
    rows, total = _challenge_board(ch.seed, mine=last.get("result"))
    best = rows[0] if rows else None
    mine_row = next((row for row in rows if row["mine"]), None)
    if view == "finished" and sender and total > (1 if mine_row else 0):
        # Someone else has played it: a sender who shared it before playing
        # (or whose friends have played since) has a result to send back now,
        # not a challenge to share.
        sender = False
    round_score = best_kept = None
    if view == "finished":
        round_score = last.get("score")
        if last.get("result") is not None and mine_row is None:
            # Their score is gone (past the retention period): just the link.
            return redirect(url_for("challenge_page", token=token))
        if round_score is None:
            # A result from before the round's own score was kept here.
            if mine_row is None:
                return redirect(url_for("challenge_page", token=token))
            round_score = mine_row["score"]
        if mine_row is not None:
            played = (round_score, -last.get("seconds", mine_row["seconds"]))
            if (mine_row["score"], -mine_row["seconds"]) > played:
                # They played again and did worse: the board keeps their best.
                best_kept = get_text("challenge_best_kept").format(
                    mine_row["score"], QUESTIONS_PER_QUIZ, mine_row["time"]
                )
    lang_name = get_text(f"lang_{ch.lang}_name")
    type_label = _challenge_type_label(ch)

    # What the page says to someone arriving from the link, and so also what a
    # chat app's link preview shows: the preview bot is always a visitor.
    if best:
        invite_headline = get_text("challenge_beat_title").format(
            best["name"] or get_text("challenge_anonymous"),
            best["score"],
            QUESTIONS_PER_QUIZ,
        )
    elif ch.host:
        invite_headline = get_text("challenge_invite_title").format(ch.host)
    else:
        invite_headline = get_text("challenge_invite_title_anon")

    if view == "finished":
        # The score a friend will find on the board, which is the player's
        # best, or this round's when it couldn't be stored.
        share_text = get_text("challenge_share_text_result").format(
            mine_row["score"] if mine_row else round_score,
            QUESTIONS_PER_QUIZ,
            lang_name,
            type_label,
        )
    else:
        share_text = get_text("challenge_share_text_invite").format(
            lang_name, type_label
        )

    return render_template(
        "challenge.html",
        invalid=False,
        view=view,
        sender=sender,
        share_first=share_first,
        ch=ch,
        token=token,
        rows=rows,
        # Everyone on the scoreboard, of whom `rows` shows the first
        # SCOREBOARD_ROWS (and the viewer's own).
        total=total,
        mine=mine_row,
        round_score=round_score,
        best_kept=best_kept,
        lang_name=lang_name,
        lang_flag=AVAILABLE_LANGUAGES[ch.lang].get("flag", ""),
        type_label=type_label,
        questions=QUESTIONS_PER_QUIZ,
        invite_headline=invite_headline,
        # The link's Start says Rematch to someone who has played it already.
        rematch=ch.seed in (session.get("challenge_me") or {}).get("played", []),
        share_url=url_for("challenge_page", token=token, _external=True),
        share_text=share_text,
        # The Start form's field: this person's name (or their login's first
        # name), else, for the sender, the one the challenge was made with.
        name=(_challenge_name_default()[0] or (ch.host if view == "ready" else "")),
        new_challenge_url=_new_challenge_url(ch),
        name_max=challenge.NAME_MAX,
        verb_view=_verb_challenge_view(ch) if ch.is_verbs else None,
        logged_in="user" in session,
        get_text=get_text,
        analytics_path=CHALLENGE_ANALYTICS_PATH,
        analytics_title=CHALLENGE_ANALYTICS_TITLE,
    )


@app.route("/challenge/<token>/start", methods=["POST"])
def challenge_start(token):
    """Seed the challenge's round and drop into its quiz.

    `sender` comes from the Start form on the sender's page, and counts only
    for the person who made the challenge: it decides the result page's
    wording, nothing about the score.
    """
    ch = challenge.Challenge.decode(token, app.secret_key)
    if not _challenge_playable(ch):
        flash(get_text("challenge_invalid_title"), "error")
        return redirect(url_for("challenge_new"))
    created = (session.get("challenge_me") or {}).get("created", [])
    sender = request.form.get("sender") == "1" and ch.seed in created
    return _begin_challenge(ch, token, request.form.get("name"), sender=sender)


@app.route("/challenge/<token>/verbs", methods=["POST"])
def challenge_add_verbs(token):
    """Add a verb challenge's verbs (one, or all of them) to the player's own list.

    The verbs are the creator's; this is how a friend takes on what they are
    learning. Additive only, like the index-card sync: a verb already on the
    list is left alone, and nothing is ever removed.
    """
    ch = challenge.Challenge.decode(token, app.secret_key)
    if ch is None or not ch.is_verbs or ch.lang not in get_languages_with_conjugation():
        flash(get_text("challenge_invalid_title"), "error")
        return redirect(url_for("challenge_new"))
    # Back to the page the button was on; each of them sends anyone it isn't
    # for to the link.
    back = {"share": "challenge_sender_page", "result": "challenge_result_page"}
    page = url_for(back.get(request.form.get("back"), "challenge_page"), token=token)
    if "user" not in session:
        _remember_login_return("pending_challenge_next", page)
        return redirect(url_for("login"))

    wanted = request.form.get("verb")
    pool = _conj_pool(ch.lang)
    verbs = [
        _normalize_infinitive(verb, ch.lang)
        for verb in ch.verbs
        if not wanted or verb == wanted
    ]
    verbs = [verb for verb in verbs if pool.verb_exists(verb)]
    if not verbs:
        # A verb this challenge doesn't have (a hand-edited form) or one the
        # pool has since lost: nothing to add, and "already on your list"
        # would be untrue.
        return redirect(page, code=303)
    user_sub = _current_user_sub()
    added = []
    for infinitive in verbs:
        if _find_user_verb(user_sub, ch.lang, infinitive) is not None:
            continue
        db.session.add(VerbCard(user_sub=user_sub, lang=ch.lang, infinitive=infinitive))
        added.append(conj_citation_form(ch.lang, infinitive))
    if added:
        db.session.commit()
        flash(
            get_text("challenge_flash_verbs_added").format(", ".join(added)), "success"
        )
    else:
        flash(get_text("challenge_flash_verbs_already"), "info")
    return redirect(page, code=303)


# Where /challenge/login may send someone back to: the create form, a
# challenge's link, its sender's page or a result. Strict, so it can't be made
# an open redirect: the path is one of those, and the query may hold only what
# urlencode() writes (a tense key's "/" or "é" comes percent-encoded).
_CHALLENGE_NEXT_RE = re.compile(
    r"/challenge(?:/[A-Za-z0-9_.-]+(?:/share|/result)?)?"
    r"(?:\?[A-Za-z0-9_.~%+=&-]*)?"
)


def _challenge_form_return():
    """The create form as this request asked for it, set to a verb round.

    Where its "log in" link comes back to, which is shown for verbs: a New
    challenge after a verb round names the language, difficulty and tenses,
    and logging in mustn't lose them. Built with urlencode(), not url_for(),
    since the query is whatever the visitor typed (`?_external=1` would make
    url_for() return an absolute URL).
    """
    args = [(k, v) for k, v in request.args.items(multi=True) if k != "kind"]
    return url_for("challenge_new") + "?" + urlencode(args + [("kind", "verbs")])


def _is_challenge_path(value):
    return isinstance(value, str) and _CHALLENGE_NEXT_RE.fullmatch(value) is not None


@app.route("/challenge/login")
def challenge_login():
    """Log in, then come back to the challenge page or form that linked here.

    A verb challenge is made from the creator's own verbs, and a player adds
    its verbs to their own list, so both need an account; neither should lose
    the challenge they were looking at on the way.
    """
    target = request.args.get("next")
    if not _is_challenge_path(target):
        target = url_for("challenge_new")
    _remember_login_return("pending_challenge_next", target)
    return redirect(url_for("login"))


def _begin_challenge(ch, token, raw_name, sender=False):
    """Seed a challenge's round in the session and redirect into its quiz.

    Shared by Accept on a challenge's link, Start on its sender's page and the
    create form's Start, which mints a challenge and plays it in one click.
    `sender` (the last two) is carried to the result page, which asks a sender
    to send the challenge and anyone else to send their result back.
    """
    if ch.is_verbs:
        return _begin_verb_challenge(ch, token, raw_name, sender)
    # The player's own dial setting, kept rather than overwritten: the round's
    # numbers are fixed by the seed, so it only matters after the challenge.
    magnitude_level = session.get("magnitude_level", 1)
    name = challenge.clean_name(raw_name)

    # No system: the session keeps the person's own, and the round runs on the
    # challenge's (_drill_number_system(), from the entry below).
    _seed_quiz_session(
        ch.lang,
        ch.mode,
        magnitude_level,
        source=quiz_stats.SOURCE_CHALLENGE,
    )
    me = dict(session.get("challenge_me") or {})
    _note_challenge_name(me, name)
    _note_challenge_player(me)
    session["challenge_me"] = me
    # No list of numbers: _challenge_numbers() works them out from the token.
    # The name goes with the round, which is scored under it: challenge_me's
    # can change before it ends (a challenge made in another tab).
    session["challenge"] = {
        "token": token,
        "seed": ch.seed,
        "sender": sender,
        "name": name,
    }
    if ch.system:
        session["challenge"]["system"] = ch.system
    # The sender has accepted nothing; tell them where the link will be instead.
    flash(
        get_text(
            "challenge_flash_started_own" if sender else "challenge_flash_started"
        ),
        "info",
    )
    return redirect(url_for(QUIZ_ENDPOINTS[ch.mode], lang_code=ch.lang))


def _begin_verb_challenge(ch, token, raw_name, sender=False):
    """Seed a verb challenge as a conjugation drill and redirect into it.

    The drill's own state, with a "challenge" entry: the routes then take
    every question from the token (_load_next_conjugation()), let a player
    without an account in, and offer no hint, whose half point would make the
    scores incomparable. Any other conjugation drill started later replaces
    it, the way any number drill ends a numbers challenge.
    """
    name = challenge.clean_name(raw_name)
    me = dict(session.get("challenge_me") or {})
    _note_challenge_name(me, name)
    _note_challenge_player(me)
    session["challenge_me"] = me
    # A numbers challenge left unfinished ends here, as a number drill would
    # end it: kept, its results page would put that half-played round on the
    # board the next time anyone opened it. The last result page closes, as
    # it does when any number drill starts.
    _drop_numbers_challenge()
    session.pop("challenge_last", None)
    session["conjugate_practice"] = {
        "lang": ch.lang,
        "tenses": list(ch.tenses),
        "persons": _verb_challenge_persons(ch.lang, ch.optional_person),
        "verb_ids": [],
        "difficulty": ch.mode,
        "sampling_mode": "random",
        "reveal_mode": "type",
        "count": QUESTIONS_PER_QUIZ,
        "asked": [],
        "score": 0,
        "total": 0,
        "current": None,
        "current_revealed": False,
        # No list of questions: _verb_challenge_plan() works them out again.
        # The name is the round's, as for a numbers challenge.
        "challenge": {
            "token": token,
            "seed": ch.seed,
            "sender": sender,
            "name": name,
        },
        "started_at": time.time(),
    }
    flash(
        get_text(
            "challenge_flash_started_own" if sender else "challenge_flash_started_verbs"
        ),
        "info",
    )
    return redirect(url_for("conjugate_practice", lang_code=ch.lang))


# ----- A finished drill, sent as a challenge -----
# A classic number drill that reached its last answer can be sent to a friend
# from its results page ("Challenge friends", under Try again): the friend
# plays the same numbers, in the same order, and the drill's score is already
# on the board as the one to beat. The token carries the numbers themselves
# (challenge.Challenge.numbers), since a random drill has no seed to redraw
# them from; from there on it is an ordinary challenge.


def _finished_drill(lang_code):
    """The number drill this session just finished, as a challenge would carry it.

    A dict of its mode, numbers, numeral system ("" for the default), score
    and time, or None. Only a classic drill that reached its last answer:
    every question answered and recorded, and its time stamped by
    _results_redirect(). Exit part-way stamps no time, so a round cut short
    is never sent as one, and a friend challenge's own round ends on its own
    page before results() could offer it. Nor a drill without a usage-count
    token (one seeded before there were any): the token is what keeps a drill
    to one challenge however often it is sent (results_challenge()).
    """
    if session.get("challenge") or session.get("learn_language") != lang_code:
        return None
    if not session.get("quiz_run"):
        return None
    mode = session.get("mode")
    if mode not in challenge.MODE_CODES:
        return None
    numbers = session.get("answered_numbers")
    seconds = session.get("quiz_seconds")
    if not (
        isinstance(numbers, list)
        and len(numbers) == QUESTIONS_PER_QUIZ
        and all(isinstance(n, int) and not isinstance(n, bool) for n in numbers)
    ):
        return None
    if not isinstance(seconds, int) or isinstance(seconds, bool):
        return None
    # Listening's recordings are per number, not per system, and a listening
    # challenge always plays the default deck's.
    system = "" if mode == "audio" else _drill_number_system(lang_code)
    if system == get_default_number_system(lang_code):
        system = ""
    return {
        "mode": mode,
        "numbers": numbers,
        "system": system,
        "score": min(max(int(session.get("score", 0)), 0), QUESTIONS_PER_QUIZ),
        "seconds": min(max(seconds, 0), challenge.MAX_SECONDS),
    }


def _drill_as_challenge(lang_code, drill, seed="", host=""):
    """The challenge that replays `drill` (from _finished_drill())."""
    return challenge.Challenge(
        lang_code,
        drill["mode"],
        seed,
        host=host,
        numbers=tuple(drill["numbers"]),
        system=drill["system"],
    )


def _drill_shared():
    """The challenge this session's finished drill was already sent as, or None.

    Keyed by the drill's usage-count token, which every drill gets its own of,
    so a second press (or Back and press again) opens the same challenge
    rather than making a second one with a board of its own. Any new number
    drill clears the session, and this with it. A dict of the challenge's
    `token` and, for its result page, the `last` it was sent with.
    """
    shared = session.get("drill_shared")
    run = session.get("quiz_run")
    if isinstance(shared, dict) and run and shared.get("run") == run:
        return shared
    return None


def _drill_shared_token():
    """The token of the challenge this drill was sent as (_drill_shared()), or None."""
    shared = _drill_shared()
    return shared.get("token") if shared else None


def _sent_drill_last(token):
    """The result-page state of the drill sent as challenge `token`, or None.

    For challenge_result_page(), when challenge_last has moved on to another
    challenge (a verb challenge played since) while the sent drill's results
    page, and its button to this result, is still there.
    """
    shared = _drill_shared()
    if shared and shared.get("token") == token and isinstance(shared.get("last"), dict):
        return shared["last"]
    return None


def _drill_challenge_view(lang_code):
    """What the results page's "Challenge friends" shows, or None for nothing.

    After the round was sent: a link to its result page. Before: the panel's
    text and name field. Nothing for a round that can't be sent, or that a
    friend couldn't play (a listening deck without enough recordings).
    """
    shared = _drill_shared_token()
    if shared:
        return {"result_url": url_for("challenge_result_page", token=shared)}
    drill = _finished_drill(lang_code)
    if drill is None or not _challenge_playable(_drill_as_challenge(lang_code, drill)):
        return None
    name, name_suggested = _challenge_name_default()
    return {
        "text": get_text("challenge_drill_text").format(
            QUESTIONS_PER_QUIZ,
            drill["score"],
            QUESTIONS_PER_QUIZ,
            challenge.format_seconds(drill["seconds"]),
        ),
        "name": name,
        "name_suggested": name_suggested,
        "login_name": _login_first_name(),
        "name_max": challenge.NAME_MAX,
    }


@app.route("/<lang_code>/results/challenge", methods=["POST"])
def results_challenge(lang_code):
    """Send the drill just finished to a friend: the same numbers, its score to beat.

    Mints a challenge carrying the round's numbers, puts the drill's score and
    time on its board under the name the panel showed, and lands on the
    player's result page, with the link to send, exactly as if they had
    played it as a challenge from its sender's page.
    """
    if not is_language_ready(lang_code):
        return redirect(url_for("index"))
    if session.get("learn_language") != lang_code:
        return redirect(url_for("results", lang_code=lang_code), code=303)
    shared = _drill_shared_token()
    if shared:
        return redirect(url_for("challenge_result_page", token=shared), code=303)
    drill = _finished_drill(lang_code)
    if drill is None:
        return redirect(url_for("results", lang_code=lang_code), code=303)
    # The panel has a name field; a request without one takes what it would
    # have shown, which the result page then shows on the board.
    if "name" in request.form:
        name = challenge.clean_name(request.form.get("name"))
    else:
        name = _challenge_name_default()[0]
    # Derived from the drill rather than drawn, as is the sender's player
    # value: two presses that race each other (a double click without JS,
    # before either response has set drill_shared) mint the same challenge
    # and the same row on its board, not two boards. Back and press again is
    # caught above, by drill_shared. _finished_drill() vouches for the token.
    run = session["quiz_run"]
    seed = challenge.derived_seed(app.secret_key, f"drill:{run}")
    ch = _drill_as_challenge(lang_code, drill, seed, host=name)
    if not _challenge_playable(ch):
        return redirect(url_for("results", lang_code=lang_code), code=303)
    me = challenge.remember_seed(session.get("challenge_me"), "created", ch.seed)
    _note_challenge_name(me, name)
    _note_challenge_player(me, run)
    session["challenge_me"] = me
    token = ch.encode(app.secret_key)
    response = _store_challenge_result(
        ch, token, name, drill["score"], drill["seconds"], sender=True
    )
    # With the result page's own state: another challenge played meanwhile
    # (a verb challenge leaves this drill's results page in place) replaces
    # challenge_last, and the button on that page must still open this.
    session["drill_shared"] = {
        "run": run,
        "token": token,
        "last": dict(session["challenge_last"]),
    }
    return response


@app.route("/privacy")
def privacy():
    """Display privacy policy page."""
    return render_template(
        "privacy.html",
        get_text=get_text,
        login_session_days=LOGIN_SESSION_DAYS,
        challenge_score_days=CHALLENGE_SCORE_DAYS,
    )


@app.route("/imprint")
def imprint():
    """Display imprint/impressum page."""
    return render_template("imprint.html", get_text=get_text)


@app.route("/about")
def about():
    """Display about page."""
    return render_template("about.html", get_text=get_text)


@app.route("/<lang_code>/learn")
def learn(lang_code):
    """Display learn/tutorial page for a specific language."""
    # Validate language
    if not is_language_ready(lang_code):
        return redirect(url_for("index"))

    if lang_code not in get_languages_with_learn_materials():
        flash(get_text("flash_learn_not_available"), "info")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    ui_lang = session.get("language", DEFAULT_UI_LANGUAGE)
    template = f"learn_{lang_code}_{ui_lang}.html"
    # The language comes from the URL, not the session: a crawler has no session,
    # and get_text would otherwise title every one of these pages "Spanish".
    context = {
        "lang_code": lang_code,
        "get_text": _text_for_language(lang_code),
        "reference_links": _reference_links(lang_code),
    }

    # Fallback to English if template doesn't exist
    try:
        return render_template(template, **context)
    except jinja2.TemplateNotFound:
        return render_template(f"learn_{lang_code}_en.html", **context)


@app.route("/<lang_code>/learn/conjugations")
def learn_conjugations(lang_code):
    """Display the verb-conjugation learn page for a language."""
    if not is_language_ready(lang_code):
        return redirect(url_for("index"))

    if lang_code not in get_languages_with_conjugation_materials():
        flash(get_text("flash_learn_not_available"), "info")
        return redirect(url_for("mode_selection", lang_code=lang_code))

    ui_lang = session.get("language", DEFAULT_UI_LANGUAGE)
    template = f"learn_conjugations_{lang_code}_{ui_lang}.html"
    context = {
        "lang_code": lang_code,
        "get_text": _text_for_language(lang_code),
        "reference_links": _reference_links(lang_code),
    }

    # Fallback to English if the UI-language variant doesn't exist.
    try:
        return render_template(template, **context)
    except jinja2.TemplateNotFound:
        return render_template(f"learn_conjugations_{lang_code}_en.html", **context)


# ===== Reference pages =====
# Landing pages for what learners search for: "French numbers 1-100", "how to
# count to 1,000 in Spanish", "German verb conjugation cheat sheet". Anonymous
# GETs whose language comes from the URL. They read no session state and write
# none, so visiting one can't disturb a drill that's in progress. The self-test on
# each page runs in the browser from the page's own tables, and its links into
# the real drills are shareable presets, so no route to practice needs an account.

REFERENCE_LINK_KEYS = {"1-100": "ref_link_100", "1-1000": "ref_link_1000"}

# Filling a number table with a compound nobody would pick is no way to show how
# compounds work, so "putting them together" is a fixed, varied handful.
REFERENCE_EXAMPLE_NUMBERS = (101, 110, 125, 347, 562, 999)

# Tenses come from each language's usefulness ranking and verbs from its pool's
# frequency order, so "cheat sheet" means the same thing in every language.
CONJ_SHEET_TENSES = 5
CONJ_SHEET_VERBS = 20


def _reference_links(lang_code, exclude=None):
    """Links from a page into this language's reference pages."""
    text = _text_for_language(lang_code)
    links = [
        {
            "url": url_for("number_reference", lang_code=lang_code, range_slug=slug),
            "label": text(REFERENCE_LINK_KEYS[slug]),
        }
        for slug in get_reference_slugs(lang_code)
    ]
    if lang_code in get_languages_with_conjugation():
        links.append(
            {
                "url": url_for("conjugation_cheat_sheet", lang_code=lang_code),
                "label": text("ref_link_cheat_sheet"),
            }
        )
    return [link for link in links if link["url"].split("?")[0] != exclude]


def _reference_page_links(lang_code):
    """Everything a reference page points on to, itself excluded."""
    text = _text_for_language(lang_code)
    links = []
    if lang_code in get_languages_with_learn_materials():
        links.append(
            {
                "url": url_for("learn", lang_code=lang_code),
                "label": text("ref_link_learn"),
            }
        )
    links.extend(_reference_links(lang_code, exclude=request.path))
    links.append(
        {
            "url": url_for("worksheet", lang_code=lang_code),
            "label": text("worksheet_title"),
        }
    )
    return links


def _reference_jsonld(name, description, teaches):
    """schema.org data for a reference page, serialized by the template's tojson."""
    return {
        "@context": "https://schema.org",
        "@type": "LearningResource",
        "name": name,
        "description": description,
        "url": _canonical_url(),
        "learningResourceType": "reference",
        "educationalLevel": "Beginner",
        "isAccessibleForFree": True,
        "inLanguage": session.get("language", DEFAULT_UI_LANGUAGE),
        "teaches": teaches,
        "provider": {
            "@type": "Organization",
            "name": "diminumero",
            "url": SITE_URL,
        },
    }


def _reference_second_system(lang_code, low, high):
    """A second ready numeral system that covers the range, for its own column."""
    default = get_default_number_system(lang_code)
    for system in get_ready_number_systems(lang_code):
        if system["key"] == default:
            continue
        deck = get_language_numbers(lang_code, system["key"])
        if all(number in deck for number in range(low, high + 1)):
            return system["key"], deck
    return None, {}


@app.route("/<lang_code>/numbers/<range_slug>")
def number_reference(lang_code, range_slug):
    """A complete number list for a language: /es/numbers/1-100 and 1-1000."""
    if not is_language_ready(lang_code):
        abort(404)
    words = get_reference_numbers(lang_code, range_slug)
    if words is None:
        abort(404)

    text = _text_for_language(lang_code)
    low, high = REFERENCE_RANGES[range_slug]
    is_long_list = high > 100

    audio_numbers = (
        _available_audio_numbers(lang_code)
        if lang_code in get_languages_with_audio_mode()
        else set()
    )
    playable_in_range = any(number in audio_numbers for number in words)

    second_system, second_words = _reference_second_system(lang_code, low, high)
    columns = [text("ref_col_word")]
    if second_system:
        default_system = get_default_number_system(lang_code)
        columns = [
            _number_system_label(lang_code, default_system),
            _number_system_label(lang_code, second_system),
        ]

    def rows(numbers):
        return [
            {
                "number": number,
                "word": words[number],
                "second_word": second_words.get(number),
                "audio": number in audio_numbers,
            }
            for number in numbers
        ]

    def hundred_blocks(step):
        return [
            {
                "caption": f"{start}–{start + step - 1}",
                "rows": rows(range(start, start + step)),
            }
            for start in range(low, high + 1, step)
        ]

    if is_long_list:
        title = text("ref_1000_title")
        description = text("ref_1000_desc")
        heading = text("ref_1000_h1")
        building_blocks = [
            {"caption": "1–20", "rows": rows(range(1, 21))},
            {"caption": text("ref_tens_caption"), "rows": rows(range(20, 100, 10))},
            {
                "caption": text("ref_hundreds_caption"),
                "rows": rows(range(100, 1001, 100)),
            },
            {
                "caption": text("ref_examples_caption"),
                "rows": rows(REFERENCE_EXAMPLE_NUMBERS),
            },
        ]
        full_list = hundred_blocks(100)
    else:
        suffix = "_audio" if playable_in_range else ""
        title = text(f"ref_100_title{suffix}")
        description = text(f"ref_100_desc{suffix}")
        heading = text("ref_100_h1")
        building_blocks = []
        full_list = hundred_blocks(10)

    g.breadcrumb_leaf = heading
    ui_lang = session.get("language", DEFAULT_UI_LANGUAGE)

    other_languages = [
        {
            "url": url_for("number_reference", lang_code=code, range_slug=range_slug),
            "label": text(f"lang_{code}_name"),
        }
        for code, info in AVAILABLE_LANGUAGES.items()
        if code != lang_code
        and info.get("ready")
        and range_slug in get_reference_slugs(code)
    ]

    return render_template(
        "number_reference.html",
        lang_code=lang_code,
        get_text=text,
        page_title=title,
        page_description=description,
        page_heading=heading,
        jsonld=_reference_jsonld(
            heading,
            description,
            f"{AVAILABLE_LANGUAGES[lang_code]['name']} numbers {range_slug}",
        ),
        pattern=render_pattern(lang_code, range_slug, words),
        pattern_translated=ui_lang == "en",
        columns=columns,
        building_blocks=building_blocks,
        full_list=full_list,
        full_list_heading=text(
            "ref_all_heading" if is_long_list else "ref_list_heading"
        ),
        is_long_list=is_long_list,
        audio_base=(
            f"{app.static_url_path}/audio/{lang_code}/" if playable_in_range else None
        ),
        has_audio_column=playable_in_range,
        # Only the systems the page has a column for: Welsh 1-1000 is decimal
        # alone, so a note about traditional Welsh would describe nothing on it.
        notes=get_notes(
            lang_code,
            system=None if second_system else get_default_number_system(lang_code),
            numbers=range(low, high + 1),
            when="reference",
            ui_lang=ui_lang,
        ),
        drill_url=url_for(
            "number_modes", lang_code=lang_code, mode="advanced", range=range_slug
        ),
        listening_url=(
            url_for("listen_modes", lang_code=lang_code, range=range_slug)
            if playable_in_range
            else None
        ),
        page_links=_reference_page_links(lang_code),
        other_languages=other_languages,
        other_languages_heading=text(
            "ref_other_languages_1000" if is_long_list else "ref_other_languages_100"
        ),
    )


def _conj_sheet_verb(lang_code, infinitive, ui_lang):
    """One verb's table: a row per person, a column per tense it actually has."""
    pool = _conj_pool(lang_code)
    forms = pool.get_verb_forms(infinitive)
    # A modal has no continuous or future; a column of dashes teaches nothing.
    tenses = [
        tense["key"]
        for tense in conj_tenses(lang_code)[:CONJ_SHEET_TENSES]
        if any(forms.get(tense["key"]) or [])
    ]
    labels = [tense_label(lang_code, key, ui_lang, infinitive) for key in tenses]

    rows = []
    for person in conj_persons(lang_code):
        cells = []
        for key, label in zip(tenses, labels):
            form = forms[key][person["index"]]
            # The same answers a drill accepts, the stored form itself aside.
            others = []
            if form:
                accepted = _conj_accepted_forms(
                    lang_code, infinitive, key, person["index"], form
                )
                others = accepted[1:]
            cells.append(
                {
                    "form": form,
                    "question": f"{infinitive} · {person['label']} · {label}",
                    "alternatives": "|".join(others),
                }
            )
        rows.append({"person": person["label"], "cells": cells})

    return {
        "infinitive": infinitive,
        "heading": conj_citation_form(lang_code, infinitive),
        "tenses": labels,
        "rows": rows,
    }


@app.route("/<lang_code>/conjugation-cheat-sheet")
def conjugation_cheat_sheet(lang_code):
    """The most useful tenses of the most common verbs, on one printable page."""
    if lang_code not in get_languages_with_conjugation():
        abort(404)

    text = _text_for_language(lang_code)
    ui_lang = session.get("language", DEFAULT_UI_LANGUAGE)
    pool = _conj_pool(lang_code)
    model_verbs = [v for v in conj_hint_model_verbs(lang_code) if pool.verb_exists(v)]
    common_verbs = pool.top_verbs(CONJ_SHEET_VERBS, exclude=set(model_verbs))

    title = text("conj_sheet_title")
    description = text("conj_sheet_desc")
    heading = text("conj_sheet_h1")
    g.breadcrumb_leaf = heading

    other_languages = [
        {
            "url": url_for("conjugation_cheat_sheet", lang_code=code),
            "label": text(f"lang_{code}_name"),
        }
        for code in get_languages_with_conjugation()
        if code != lang_code
    ]

    return render_template(
        "conjugation_cheat_sheet.html",
        lang_code=lang_code,
        get_text=text,
        page_title=title,
        page_description=description,
        page_heading=heading,
        jsonld=_reference_jsonld(
            heading,
            description,
            f"{AVAILABLE_LANGUAGES[lang_code]['name']} verb conjugation",
        ),
        tense_summary=[
            {
                "label": tense_label(lang_code, tense["key"], ui_lang),
                "hint": tense_hint(lang_code, tense["key"], ui_lang),
            }
            for tense in conj_tenses(lang_code)[:CONJ_SHEET_TENSES]
        ],
        model_verbs=[_conj_sheet_verb(lang_code, v, ui_lang) for v in model_verbs],
        common_verbs=[_conj_sheet_verb(lang_code, v, ui_lang) for v in common_verbs],
        practice_url=url_for("conjugate", lang_code=lang_code),
        page_links=_reference_page_links(lang_code),
        other_languages=other_languages,
    )


@app.route("/login")
def login():
    """Redirect the user to Auth0 Universal Login."""
    return oauth.auth0.authorize_redirect(
        redirect_uri=url_for("callback", _external=True)
    )


# Where /callback sends someone back to: a shared deck's import page, or a
# challenge page or form. One slot in effect, since setting either clears the
# other: the page that sent them to log in last is the one they want, and an
# errand they abandoned at Auth0 earlier must not take its place.
_LOGIN_RETURN_KEYS = ("pending_import_token", "pending_challenge_next")


def _remember_login_return(key, value):
    for other in _LOGIN_RETURN_KEYS:
        session.pop(other, None)
    session[key] = value


@app.route("/callback")
def callback():
    """Handle the Auth0 OIDC callback and store the user on the session."""
    # OAuthError covers both upstream errors relayed by Auth0 (?error=...) and
    # Authlib's state mismatch (double login tabs, back button, lost session
    # cookie). Redirect to the index rather than /login: with an active Auth0
    # SSO session a persistent failure would otherwise redirect-loop.
    try:
        token = oauth.auth0.authorize_access_token()
    except OAuthError as exc:
        app.logger.warning("Auth0 callback failed: %s", exc)
        flash(get_text("flash_login_failed"), "error")
        return redirect(url_for("index"))
    session["user"] = token["userinfo"]
    # If the user was sent to /login from a share URL, route them back to it.
    pending_token = session.pop("pending_import_token", None)
    pending_challenge = session.pop("pending_challenge_next", None)
    if pending_token:
        return redirect(url_for("cards_import", token=pending_token))
    if _is_challenge_path(pending_challenge):
        return redirect(pending_challenge)
    return redirect(url_for("cards"))


@app.route("/logout")
def logout():
    """Clear the local session and bounce through Auth0's /v2/logout."""
    session.pop("user", None)
    domain = os.environ.get("AUTH0_DOMAIN")
    client_id = os.environ.get("AUTH0_CLIENT_ID")
    if not domain or not client_id:
        return redirect(url_for("index"))
    params = urlencode(
        {
            "returnTo": url_for("index", _external=True),
            "client_id": client_id,
        },
        quote_via=quote_plus,
    )
    return redirect(f"https://{domain}/v2/logout?{params}")


def _current_user_sub() -> str:
    """Return the Auth0 sub for the logged-in user; login_required guarantees presence."""
    return session["user"]["sub"]


def _user_card_or_404(card_id: int) -> Card:
    """Fetch a card and 404 if it does not belong to the current user."""
    card = db.session.get(Card, card_id)
    if card is None or card.user_sub != _current_user_sub():
        from flask import abort

        abort(404)
    return card


def _find_duplicate_card(
    user_sub: str, front: str, back: str, exclude_id: int | None = None
) -> Card | None:
    """Return the user's existing card whose normalized (front, back) matches, or None.

    Mirrors the dedup used by the deck-import flow so all write paths share one rule.
    """
    target = (quiz_logic.normalize_text(front), quiz_logic.normalize_text(back))
    query = db.session.query(Card).filter(Card.user_sub == user_sub)
    if exclude_id is not None:
        query = query.filter(Card.id != exclude_id)
    for card in query.all():
        if (
            quiz_logic.normalize_text(card.front),
            quiz_logic.normalize_text(card.back),
        ) == target:
            return card
    return None


@app.route("/cards")
@login_required
def cards():
    """List the user's index cards + create form."""
    user_cards = (
        db.session.query(Card)
        .filter_by(user_sub=_current_user_sub())
        .order_by(Card.created_at.desc())
        .all()
    )
    edit_id = request.args.get("edit", type=int)
    edit_card = None
    if edit_id is not None:
        candidate = db.session.get(Card, edit_id)
        if candidate is not None and candidate.user_sub == _current_user_sub():
            edit_card = candidate
    practice_lang = session.get("learn_language")
    if practice_lang and is_language_ready(practice_lang):
        practice_numbers_url = url_for("mode_selection", lang_code=practice_lang)
    else:
        practice_numbers_url = url_for("index")
    stats = _build_cards_dashboard_stats(user_cards)
    importable = _importable_card_verbs(_current_user_sub(), user_cards)
    importable_verbs = {
        card.id: {"lang": lang, "infinitive": inf} for card, lang, inf in importable
    }
    return render_template(
        "cards.html",
        user=session["user"],
        cards=user_cards,
        edit_card=edit_card,
        practice_numbers_url=practice_numbers_url,
        get_text=get_text,
        stats=stats,
        importable_verbs=importable_verbs,
        importable_verb_count=len(importable),
    )


def _build_cards_dashboard_stats(user_cards: list[Card]) -> dict:
    """Derive aggregate dashboard stats from a user's cards."""
    total_cards = len(user_cards)
    total_attempts = sum(c.times_practiced for c in user_cards)
    total_correct = sum(c.times_correct for c in user_cards)
    overall_accuracy = total_correct / total_attempts if total_attempts else None

    buckets = {"unpracticed": 0, "weak": 0, "medium": 0, "strong": 0}
    for c in user_cards:
        s = c.score
        if s is None:
            buckets["unpracticed"] += 1
        elif s < 0.5:
            buckets["weak"] += 1
        elif s < 0.8:
            buckets["medium"] += 1
        else:
            buckets["strong"] += 1

    practiced = [c for c in user_cards if c.score is not None]
    # The three dashboard lists map to the three non-unpracticed buckets so each
    # is a well-defined, disjoint category (a card lives in exactly one). Each
    # list is shuffled so the on-page preview shows a *random* sample of the
    # category; the template caps the visible rows and folds out the rest.
    rng = secrets.SystemRandom()
    new_cards = [c for c in user_cards if c.score is None]
    weak_cards = [c for c in practiced if c.score < 0.5]
    needs_work = [c for c in practiced if 0.5 <= c.score < 0.8]
    strongest = [c for c in practiced if c.score >= 0.8]
    rng.shuffle(new_cards)
    rng.shuffle(weak_cards)
    rng.shuffle(needs_work)
    rng.shuffle(strongest)

    stats = {
        "total_cards": total_cards,
        "total_attempts": total_attempts,
        "total_correct": total_correct,
        "overall_accuracy": overall_accuracy,
        "unpracticed": buckets["unpracticed"],
        "buckets": buckets,
        "new_cards": new_cards,
        "weak_cards": weak_cards,
        "needs_work": needs_work,
        "strongest": strongest,
    }

    return stats


@app.route("/cards", methods=["POST"])
@login_required
def cards_create():
    """Create a new index card from the form on /cards."""
    front = (request.form.get("front") or "").strip()
    back = (request.form.get("back") or "").strip()
    if not front or not back:
        flash(get_text("cards_flash_both_sides_required"), "error")
        return redirect(url_for("cards"))
    user_sub = _current_user_sub()
    if _find_duplicate_card(user_sub, front, back) is not None:
        flash(get_text("cards_flash_duplicate_create"), "info")
        return redirect(url_for("cards"))
    card = Card(user_sub=user_sub, front=front, back=back)
    db.session.add(card)
    db.session.commit()
    flash(get_text("cards_flash_created"), "success")
    return redirect(url_for("cards"))


@app.route("/cards/<int:card_id>/edit", methods=["POST"])
@login_required
def cards_edit(card_id: int):
    """Update both sides of an existing card."""
    card = _user_card_or_404(card_id)
    front = (request.form.get("front") or "").strip()
    back = (request.form.get("back") or "").strip()
    if not front or not back:
        flash(get_text("cards_flash_both_sides_required"), "error")
        return redirect(url_for("cards", edit=card_id))
    if _find_duplicate_card(card.user_sub, front, back, exclude_id=card_id) is not None:
        flash(get_text("cards_flash_duplicate_edit"), "info")
        return redirect(url_for("cards"))
    card.front = front
    card.back = back
    db.session.commit()
    flash(get_text("cards_flash_updated"), "success")
    return redirect(url_for("cards"))


@app.route("/cards/<int:card_id>/delete", methods=["POST"])
@login_required
def cards_delete(card_id: int):
    """Permanently remove a card."""
    card = _user_card_or_404(card_id)
    db.session.delete(card)
    db.session.commit()
    flash(get_text("cards_flash_deleted"), "info")
    return redirect(url_for("cards"))


# ----- JSON cards API (in-place updates from /cards) -----------------------


@app.route("/api/cards", methods=["POST"])
@login_required
def api_cards_create():
    payload = request.get_json(silent=True) or {}
    front = (payload.get("front") or "").strip()
    back = (payload.get("back") or "").strip()
    if not front or not back:
        return jsonify(
            {"ok": False, "error": get_text("cards_flash_both_sides_required")}
        ), 400
    user_sub = _current_user_sub()
    existing = _find_duplicate_card(user_sub, front, back)
    if existing is not None:
        return jsonify(
            {
                "ok": True,
                "duplicate": True,
                "card": existing.to_dict(),
                **_verb_sync_fields(user_sub, existing),
            }
        )
    card = Card(user_sub=user_sub, front=front, back=back)
    db.session.add(card)
    db.session.commit()
    return jsonify(
        {
            "ok": True,
            "card": card.to_dict(),
            **_verb_sync_fields(user_sub, card),
        }
    )


@app.route("/api/cards/<int:card_id>", methods=["PATCH"])
@login_required
def api_cards_update(card_id: int):
    card = _user_card_or_404(card_id)
    payload = request.get_json(silent=True) or {}
    front = (payload.get("front") or "").strip()
    back = (payload.get("back") or "").strip()
    if not front or not back:
        return jsonify(
            {"ok": False, "error": get_text("cards_flash_both_sides_required")}
        ), 400
    if _find_duplicate_card(card.user_sub, front, back, exclude_id=card_id) is not None:
        return jsonify(
            {
                "ok": True,
                "duplicate": True,
                "card": card.to_dict(),
                **_verb_sync_fields(card.user_sub, card),
            }
        )
    card.front = front
    card.back = back
    db.session.commit()
    return jsonify(
        {
            "ok": True,
            "card": card.to_dict(),
            **_verb_sync_fields(card.user_sub, card),
        }
    )


@app.route("/api/cards/<int:card_id>", methods=["DELETE"])
@login_required
def api_cards_delete(card_id: int):
    card = _user_card_or_404(card_id)
    db.session.delete(card)
    db.session.commit()
    return jsonify({"ok": True})


# ----- Deck sharing --------------------------------------------------------

# Token length is 32 hex chars (128 bits of entropy) — long enough that
# guessing a valid share is computationally infeasible, short enough to
# paste into a chat.
SHARE_TOKEN_BYTES = 16


def _generate_share_token() -> str:
    return secrets.token_hex(SHARE_TOKEN_BYTES)


@app.route("/api/cards/share", methods=["POST"])
@login_required
def api_cards_share():
    """Snapshot the user's deck into a DeckShare and return its public URL."""
    user_sub = _current_user_sub()
    cards = (
        db.session.query(Card)
        .filter_by(user_sub=user_sub)
        .order_by(Card.created_at.asc())
        .all()
    )
    if not cards:
        return jsonify(
            {"ok": False, "error": get_text("cards_share_flash_empty_deck")}
        ), 400
    snapshot = [{"front": c.front, "back": c.back} for c in cards]
    user = session.get("user") or {}
    owner_name = user.get("name") or user.get("nickname") or user.get("email")
    share = DeckShare(
        token=_generate_share_token(),
        owner_sub=user_sub,
        owner_name=owner_name,
        cards_json=json.dumps(snapshot),
    )
    db.session.add(share)
    db.session.commit()
    url = url_for("cards_import", token=share.token, _external=True)
    return jsonify({"ok": True, "url": url, "count": len(snapshot)})


@app.route("/cards/import/<token>", methods=["GET"])
def cards_import(token: str):
    """Show a preview of a shared deck and offer to import it."""
    share = db.session.query(DeckShare).filter_by(token=token).first()
    if share is None:
        return render_template(
            "cards_import.html",
            share=None,
            get_text=get_text,
        ), 404
    if "user" not in session:
        # Stash the import target on the session so post-login we can route back.
        _remember_login_return("pending_import_token", token)
        return redirect(url_for("login"))
    return render_template(
        "cards_import.html",
        share=share,
        card_count=len(share.cards),
        is_own=share.owner_sub == _current_user_sub(),
        get_text=get_text,
    )


@app.route("/cards/import/<token>", methods=["POST"])
@login_required
def cards_import_apply(token: str):
    """Copy the shared deck into the recipient's account, skipping duplicates."""
    share = db.session.query(DeckShare).filter_by(token=token).first()
    if share is None:
        flash(get_text("cards_share_flash_not_found"), "error")
        return redirect(url_for("cards"))
    user_sub = _current_user_sub()
    existing = (
        db.session.query(Card.front, Card.back).filter_by(user_sub=user_sub).all()
    )
    seen = {
        (quiz_logic.normalize_text(f), quiz_logic.normalize_text(b))
        for f, b in existing
    }
    imported = 0
    skipped = 0
    for entry in share.cards:
        front = (entry.get("front") or "").strip()
        back = (entry.get("back") or "").strip()
        if not front or not back:
            continue
        key = (quiz_logic.normalize_text(front), quiz_logic.normalize_text(back))
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        db.session.add(Card(user_sub=user_sub, front=front, back=back))
        imported += 1
    db.session.commit()
    flash(
        get_text("cards_share_flash_imported").format(imported, skipped),
        "success",
    )
    return redirect(url_for("cards"))


# ----- Feedback poll -------------------------------------------------------

_POLL_COLOR_SCHEMES = {"dark", "light", "no_preference"}
_POLL_AWARE = {"yes", "no"}
_POLL_DEVICES = {"mobile", "desktop"}
_POLL_FREEFORM_MAX = 2000


@app.route("/api/poll", methods=["POST"])
def api_poll_submit():
    payload = request.get_json(silent=True) or {}
    color = payload.get("color_scheme_pref")
    aware = payload.get("cards_aware")
    device = payload.get("device")
    if (
        color not in _POLL_COLOR_SCHEMES
        or aware not in _POLL_AWARE
        or device not in _POLL_DEVICES
    ):
        return jsonify({"ok": False, "error": "invalid"}), 400
    freeform = (payload.get("freeform") or "").strip()[:_POLL_FREEFORM_MAX] or None
    user = session.get("user") or {}
    user_sub = user.get("sub") if isinstance(user, dict) else None
    ua = (request.headers.get("User-Agent") or "")[:512] or None
    response = PollResponse(
        user_sub=user_sub,
        color_scheme_pref=color,
        cards_aware=aware,
        device=device,
        freeform=freeform,
        user_agent=ua,
    )
    db.session.add(response)
    db.session.commit()
    return jsonify({"ok": True})


# ----- Practice session ----------------------------------------------------

# Floor weight for the prioritized sampling strategy: a card with a perfect
# score still gets sampled with non-zero probability so review sessions don't
# completely exclude mastered vocabulary.
PRIORITIZED_EPSILON = 0.05
# Days since the last attempt at which a card reaches its full spacing boost.
# Below this the multiplier ramps linearly from 1.0; above it, it is capped at
# PRIORITIZED_SPACING_MAX so an ancient card cannot crowd out a weak one.
PRIORITIZED_SPACING_DAYS = 2.0
PRIORITIZED_SPACING_MAX = 4.0


def _pick_prompt_side(direction: str) -> str:
    """Return 'front' or 'back' as the side to *show* the user as the prompt."""
    if direction == "front_to_back":
        return "front"
    if direction == "back_to_front":
        return "back"
    return "front" if secrets.randbelow(2) == 0 else "back"


def _acceptable_answers(card: Card, prompt_side: str) -> list[str]:
    """Every answer-side string accepted for the prompt of `card`.

    Includes the card itself plus any sibling owned by the same user
    whose prompt-side text normalizes to the same value. This lets two
    cards that share a prompt (e.g. "sometimes" → "a veces" and
    "sometimes" → "algunas veces") accept either back as a correct
    answer regardless of which one the sampler picked.
    """
    prompt_text = card.front if prompt_side == "front" else card.back
    target = quiz_logic.normalize_text(prompt_text)
    siblings = db.session.query(Card).filter_by(user_sub=card.user_sub).all()
    accepted = []
    for c in siblings:
        sib_prompt = c.front if prompt_side == "front" else c.back
        if quiz_logic.normalize_text(sib_prompt) == target:
            accepted.append(c.back if prompt_side == "front" else c.front)
    return accepted


def _pick_best_validation(results: list[dict]) -> dict:
    """Choose the partial-answer feedback that best fits what the user is
    typing. Prefer a complete-and-correct match; otherwise maximise the
    count of words marked correct/incomplete and minimise incorrect ones.
    """

    def key(r):
        words = r.get("words", [])
        correct = sum(1 for w in words if w["status"] == "correct")
        incomplete = sum(1 for w in words if w["status"] == "incomplete")
        incorrect = sum(1 for w in words if w["status"] == "incorrect")
        return (
            1 if r.get("is_correct") else 0,
            correct + incomplete,
            -incorrect,
        )

    return max(results, key=key)


def _days_since(ts: datetime | None) -> float | None:
    """Whole and fractional days since `ts`, or None if there is no timestamp.

    Columns are declared without `timezone=True`, so a value read back from
    SQLite (and from Postgres) is naive even though `_utcnow()` wrote an aware
    one. Assume UTC for a naive value rather than letting the subtraction raise.
    """
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0)


def _spacing_multiplier(card: Card | VerbCard | ConjugationStat) -> float:
    """How much to float a card back up for not having been seen lately.

    Ramps 1.0 -> PRIORITIZED_SPACING_MAX over PRIORITIZED_SPACING_DAYS. A card
    with no recorded attempt (never practiced, or practiced before the column
    existed) gets a neutral 1.0: unknown is not the same as stale, and an
    unpracticed card is already at the top of the weighting on its own terms.
    """
    days = _days_since(card.last_practiced_at)
    if days is None:
        return 1.0
    return min(1.0 + days / PRIORITIZED_SPACING_DAYS, PRIORITIZED_SPACING_MAX)


def _priority_weight(item: Card | VerbCard | ConjugationStat | None) -> float:
    """The prioritized sampler's weight for one card, verb or tense/person cell.

    Weight = ((1 - score)^2 + 1/(1 + times_practiced)^2 + epsilon) * spacing.
    ``None`` is something with no row yet (a tense/person never asked): no
    score, no attempts, no spacing signal. See `_pick_weighted_card`.
    """
    if item is None:
        score, practiced, spacing = None, 0, 1.0
    else:
        score, practiced = item.score, item.times_practiced
        spacing = _spacing_multiplier(item)
    return (
        (1.0 - (score if score is not None else 0.0)) ** 2
        + 1.0 / (1.0 + practiced) ** 2
        + PRIORITIZED_EPSILON
    ) * spacing


def _pick_weighted_card(candidates: list[Card | VerbCard]) -> Card | VerbCard:
    """Pick a card weighted toward weak, unfamiliar and long-unseen cards.

    Weight = ((1 - score)^2 + 1/(1 + times_practiced)^2 + epsilon) * spacing.

    Squaring both terms is what separates a mastered card from a shaky one.
    The previous linear form floored a mastered card at ~0.19 against a weak
    card's ~0.99 — only 5:1 — and in a mature deck the mastered *majority*
    then took two thirds of every round on headcount alone. Squaring widens
    that to ~30:1, and dropping epsilon lowers the floor it cannot fall below.

    The scarcity term still keeps lightly-practiced cards in rotation (a card
    answered correctly once cannot update its score until it is sampled again)
    but now decays fast enough that three correct answers no longer buy a card
    a third of a struggling card's weight.

    Sharper weights alone cannot fix a deck that is 90% mastered, though: 55
    small numbers still outweigh 5 large ones. The spacing multiplier is what
    decides *which* mastered card comes back — the one not seen in a fortnight
    rather than the one answered an hour ago.
    """
    weights = [_priority_weight(card) for card in candidates]
    chosen = secrets.SystemRandom().choices(candidates, weights=weights, k=1)[0]
    if os.environ.get("LOG_CARD_SAMPLING"):
        breakdown = ", ".join(f"{c.id}:{w:.2f}" for c, w in zip(candidates, weights))
        app.logger.info("card_sampling chosen=%s from {%s}", chosen.id, breakdown)
    return chosen


def _load_next_card(state: dict) -> Card | None:
    """Pick the next unasked card for this practice session, advance state."""
    asked = set(state.get("asked_ids", []))
    candidates = (
        db.session.query(Card)
        .filter_by(user_sub=_current_user_sub())
        .filter(~Card.id.in_(asked) if asked else db.true())
        .all()
    )
    if state.get("weak_only"):
        # Score is a Python property, so filter in memory. Weak == practiced
        # cards with sub-50% accuracy in the rolling window; unpracticed cards
        # are excluded because they aren't "weak" — they're untouched.
        candidates = [c for c in candidates if c.score is not None and c.score < 0.5]
    allowed_ids = state.get("allowed_card_ids")
    if allowed_ids:
        allowed = set(allowed_ids)
        candidates = [c for c in candidates if c.id in allowed]
    if not candidates:
        return None
    if state.get("sampling_mode") == "prioritized":
        card = _pick_weighted_card(candidates)
    else:
        card = candidates[secrets.randbelow(len(candidates))]
    state["current_card_id"] = card.id
    state["current_prompt_side"] = _pick_prompt_side(state["direction"])
    state["current_revealed"] = False
    return card


@app.route("/cards/practice/start", methods=["POST"])
@login_required
def cards_practice_start():
    """Initialize a new practice session and redirect to the first question."""
    direction = request.form.get("direction", "back_to_front")
    if direction not in ("front_to_back", "back_to_front", "random"):
        direction = "back_to_front"
    sampling_mode = request.form.get("sampling_mode", "prioritized")
    if sampling_mode not in ("random", "prioritized"):
        sampling_mode = "prioritized"
    difficulty = request.form.get("difficulty", "advanced")
    if difficulty not in ("advanced", "hardcore"):
        difficulty = "advanced"
    reveal_mode = request.form.get("reveal_mode", "type")
    if reveal_mode not in ("type", "click"):
        reveal_mode = "type"
    try:
        count = int(request.form.get("count", 10))
    except (TypeError, ValueError):
        count = 10
    count = max(1, min(count, 100))
    recap = request.form.get("recap")
    # "weakest" is the legacy name for the "needs work" (medium) bucket.
    if recap == "weakest":
        recap = "needs_work"
    if recap not in ("new", "weak", "needs_work", "strongest"):
        recap = None
    # Legacy: weak_only=1 maps onto recap=weak so older callers keep working.
    if recap is None and request.form.get("weak_only") in ("1", "true", "on"):
        recap = "weak"
    weak_only = recap == "weak"
    allowed_card_ids: list[int] = []
    if recap is not None:
        all_cards = db.session.query(Card).filter_by(user_sub=_current_user_sub()).all()
        if recap == "new":
            pool = [c for c in all_cards if c.score is None]
            empty_flash = "cards_flash_need_cards"
        elif recap == "weak":
            pool = [c for c in all_cards if c.score is not None and c.score < 0.5]
            empty_flash = "cards_flash_no_weak_cards"
        elif recap == "needs_work":
            pool = [
                c for c in all_cards if c.score is not None and 0.5 <= c.score < 0.8
            ]
            empty_flash = "cards_flash_need_cards"
        else:  # strongest
            pool = [c for c in all_cards if c.score is not None and c.score >= 0.8]
            empty_flash = "cards_flash_need_cards"
        if not pool:
            flash(get_text(empty_flash), "info")
            return redirect(url_for("cards"))
        # Recap draws a random sample from the whole category. The session size
        # comes from the "Cards per round" setting (clamped to the pool), and
        # sampling is forced to random so every card in the bucket is fair game.
        allowed_card_ids = [c.id for c in pool]
        sampling_mode = "random"
        count = min(count, len(allowed_card_ids))
    else:
        have_any = (
            db.session.query(Card.id).filter_by(user_sub=_current_user_sub()).first()
            is not None
        )
        if not have_any:
            flash(get_text("cards_flash_need_cards"), "info")
            return redirect(url_for("cards"))
    session["card_practice"] = {
        "direction": direction,
        "sampling_mode": sampling_mode,
        "difficulty": difficulty,
        "reveal_mode": reveal_mode,
        "count": count,
        "weak_only": weak_only,
        "recap": recap,
        "allowed_card_ids": allowed_card_ids,
        "asked_ids": [],
        "score": 0,
        "total": 0,
        "current_card_id": None,
        "current_prompt_side": None,
        "current_revealed": False,
    }
    return redirect(url_for("cards_practice"))


def _get_practice_state() -> dict | None:
    return session.get("card_practice")


def _save_practice_state(state: dict) -> None:
    session["card_practice"] = state
    session.modified = True


@app.route("/cards/practice", methods=["GET", "POST"])
@login_required
def cards_practice():
    """Show the current practice card or process an answer/reveal."""
    state = _get_practice_state()
    if state is None:
        return redirect(url_for("cards"))

    if request.method == "POST":
        card = (
            db.session.get(Card, state["current_card_id"])
            if state.get("current_card_id")
            else None
        )
        if card is None or card.user_sub != _current_user_sub():
            session.pop("card_practice", None)
            return redirect(url_for("cards"))

        prompt_side = state["current_prompt_side"]
        correct_answer = card.back if prompt_side == "front" else card.front

        if "reveal" in request.form:
            # Two-step reveal: record the wrong attempt now, but keep the card
            # mounted so the next GET can render the answer prominently. The
            # user explicitly clicks Next to advance.
            state["total"] += 1
            card.times_practiced += 1
            card.record_attempt(False)
            state["current_revealed"] = True
            db.session.commit()
            _save_practice_state(state)
            return redirect(url_for("cards_practice"))

        if "next" in request.form:
            # Advance from a revealed card. DB writes already happened on reveal.
            # In "type" reveal mode the user must retype the shown answer before
            # advancing, so gate the advance on a correct typed answer (the
            # client enforces this too, but never trust the client). A wrong or
            # empty answer keeps the card mounted and revealed.
            if state.get("reveal_mode", "type") == "type":
                user_answer = (request.form.get("answer") or "").strip()
                acceptable = _acceptable_answers(card, prompt_side)
                if not (
                    user_answer
                    and any(
                        quiz_logic.check_answer_advanced(user_answer, a)
                        for a in acceptable
                    )
                ):
                    return redirect(url_for("cards_practice"))
            state["current_revealed"] = False
            state["asked_ids"].append(card.id)
            state["current_card_id"] = None
            _save_practice_state(state)
            return redirect(url_for("cards_practice"))

        # A revealed card has already recorded its (wrong) attempt; only a
        # `next` advances it. Ignore a stray answer POST so the question can't
        # be counted twice (the reveal-retype form must submit with `next`).
        if state.get("current_revealed"):
            return redirect(url_for("cards_practice"))

        user_answer = (request.form.get("answer") or "").strip()
        acceptable = _acceptable_answers(card, prompt_side)
        if user_answer and any(
            quiz_logic.check_answer_advanced(user_answer, a) for a in acceptable
        ):
            state["score"] += 1
            state["total"] += 1
            card.times_practiced += 1
            card.times_correct += 1
            card.record_attempt(True)
            flash(get_text("cards_flash_correct"), "success")
        else:
            # Wrong final submit: count as attempted, show correct answer.
            flash(
                get_text("cards_flash_incorrect").format(correct_answer),
                "error",
            )
            state["total"] += 1
            card.times_practiced += 1
            card.record_attempt(False)

        db.session.commit()
        state["asked_ids"].append(card.id)
        state["current_card_id"] = None
        _save_practice_state(state)
        return redirect(url_for("cards_practice"))

    # GET: load (or re-load) current card.
    count = state.get("count", 10)

    if state.get("current_card_id") is None:
        # End the round once the user has been asked `count` questions, even if
        # more unseen cards exist in their deck. Checked only when no card is
        # mounted: after a reveal the card stays mounted (with total already
        # incremented) so it must still render; the "next" POST clears it.
        if state["total"] >= count:
            return redirect(url_for("cards_practice_results"))
        next_card = _load_next_card(state)
        if next_card is None:
            _save_practice_state(state)
            return redirect(url_for("cards_practice_results"))
        _save_practice_state(state)
        card = next_card
    else:
        card = db.session.get(Card, state["current_card_id"])
        if card is None or card.user_sub != _current_user_sub():
            session.pop("card_practice", None)
            return redirect(url_for("cards"))

    prompt_side = state["current_prompt_side"]
    prompt_text = card.front if prompt_side == "front" else card.back
    correct_answer = card.back if prompt_side == "front" else card.front

    total_cards = (
        db.session.query(Card.id).filter_by(user_sub=_current_user_sub()).count()
    )

    difficulty = state.get("difficulty", "advanced")
    revealed = bool(state.get("current_revealed"))
    # If this card is a pool verb the user hasn't added to conjugation practice
    # yet, expose its infinitive + language so the page can offer a one-click add.
    verb_match = _importable_verb_for_card(_current_user_sub(), card)
    verb_lang, verb_infinitive = verb_match if verb_match else (None, None)
    # Only leak the correct answer to the page in hardcore mode (JS needs it
    # for client-side green/red feedback) or when the card has been revealed
    # (template renders it as the prominent study display).
    return render_template(
        "cards_practice.html",
        user=session["user"],
        prompt_text=prompt_text,
        correct_answer=correct_answer
        if (revealed or difficulty == "hardcore")
        else None,
        difficulty=difficulty,
        revealed=revealed,
        reveal_mode=state.get("reveal_mode", "type"),
        score=state["score"],
        total=state["total"],
        max_questions=min(count, total_cards),
        verb_infinitive=verb_infinitive,
        verb_lang=verb_lang,
        get_text=get_text,
    )


@app.route("/cards/practice/results")
@login_required
def cards_practice_results():
    """Show the final practice score and clear the session state."""
    state = session.pop("card_practice", None)
    if state is None:
        return redirect(url_for("cards"))
    score = state.get("score", 0)
    total = state.get("total", 0)
    percentage = (score / total * 100) if total else 0
    return render_template(
        "cards_results.html",
        user=session["user"],
        score=score,
        total=total,
        percentage=percentage,
        # Settings echoed back so "Try Again" can restart the same session.
        practice_settings={
            "direction": state.get("direction", "back_to_front"),
            "sampling_mode": state.get("sampling_mode", "prioritized"),
            "difficulty": state.get("difficulty", "advanced"),
            "reveal_mode": state.get("reveal_mode", "type"),
            "count": state.get("count", 10),
            "recap": state.get("recap"),
        },
        get_text=get_text,
    )


@app.route("/api/cards/validate", methods=["POST"])
@login_required
def cards_validate_api():
    """Live word-by-word validation for the current practice card."""
    state = _get_practice_state()
    if state is None or not state.get("current_card_id"):
        return jsonify({"error": "No active practice card"}), 400
    # Hardcore mode deliberately withholds intermediate feedback — refuse the
    # call so an inspect-and-fetch workaround can't bypass it.
    if state.get("difficulty") == "hardcore":
        return jsonify({"error": "Validation disabled in hardcore mode"}), 400

    card = db.session.get(Card, state["current_card_id"])
    if card is None or card.user_sub != _current_user_sub():
        return jsonify({"error": "Card not found"}), 404

    prompt_side = state["current_prompt_side"]

    user_input = (request.json or {}).get("input", "")
    # `lang_code="es"` forces the word_based strategy regardless of the card's
    # actual language — fine for free-form vocabulary.
    acceptable = _acceptable_answers(card, prompt_side)
    results = [
        quiz_logic.validate_partial_answer(user_input, a, "es") for a in acceptable
    ]
    return jsonify(_pick_best_validation(results))


# ----- Verb conjugation practice -------------------------------------------
#
# A third user-owned practice section (alongside cards) for conjugating verbs,
# per language (Spanish and German today). The user builds a personal pool of
# verbs drawn from the language's global pool
# (languages/<lang>/conjugations.json); a session asks them to conjugate
# verb + pronoun + tense. Mirrors the cards subsystem: VerbCard model, advanced/
# hardcore typed answers with live word highlighting, 10 questions by default.


def _user_verb_or_404(verb_id: int) -> VerbCard:
    """Fetch a VerbCard and 404 if it does not belong to the current user."""
    verb = db.session.get(VerbCard, verb_id)
    if verb is None or verb.user_sub != _current_user_sub():
        from flask import abort

        abort(404)
    return verb


def _user_verbs(lang_code: str) -> list[VerbCard]:
    return (
        db.session.query(VerbCard)
        .filter_by(user_sub=_current_user_sub(), lang=lang_code)
        .order_by(VerbCard.created_at.desc())
        .all()
    )


def _pool_infinitive(key: str, lang_code: str) -> str:
    """What an already-lowercased ``key`` is called in one language's pool."""
    # English cites a verb with "to" ("to go"); the pool holds the bare form.
    particle = conj_infinitive_particle(lang_code)
    if particle and key.startswith(f"{particle} "):
        key = key[len(particle) + 1 :].strip()
    return _conj_pool(lang_code).canonical_infinitive(key)


def _normalize_infinitive(value: str, lang_code: str | None = None) -> str:
    key = (value or "").strip().lower()
    return _pool_infinitive(key, lang_code) if lang_code else key


def _find_user_verb(user_sub: str, lang_code: str, infinitive: str) -> VerbCard | None:
    """Return the user's VerbCard for an infinitive (case-insensitive), or None."""
    key = _normalize_infinitive(infinitive)
    if not key:
        return None
    for verb in (
        db.session.query(VerbCard).filter_by(user_sub=user_sub, lang=lang_code).all()
    ):
        if _normalize_infinitive(verb.infinitive) == key:
            return verb
    return None


# ----- Cards <-> conjugation sync ------------------------------------------
# An index card and a conjugation verb are linked purely by value: a card whose
# front or back is an infinitive in one of the global pools can become a
# VerbCard, and a VerbCard whose infinitive isn't yet a card side can become a
# card. The sync is additive only — neither side is deleted when the other is.


def _card_scan_order(lang_code: str | None = None) -> list[list[str]]:
    """The pools a card is searched in: groups of languages, tried in turn.

    ``lang_code`` searches that one pool. Without it a language flagged
    ``card_scan_opt_in`` is left out: English is the side most cards carry as
    the *translation*, and its verbs are spelled like its nouns, so "book /
    Buch" would be offered as a verb and "live / vivir" would stop meaning the
    Spanish one. Someone learning that language is the exception, because for
    them it is the verb they came for, so it goes first and "go / gehen" means
    "go" whichever side it is on.
    """
    if lang_code:
        return [[lang_code]]
    codes = get_languages_with_conjugation()
    order = [[code for code in codes if not conj_card_scan_opt_in(code)]]
    learning = session.get("learn_language") if has_request_context() else None
    if learning in codes and conj_card_scan_opt_in(learning):
        order.insert(0, [learning])
    return order


def _match_card_in(card: Card, scan_order: list[list[str]]) -> tuple[str, str] | None:
    """Search a card in ``scan_order``: per group the front first, then the back;
    per side, the group's languages in registry order. Exact against each pool.
    """
    sides = [(side or "").strip().lower() for side in (card.front, card.back)]
    for codes in scan_order:
        for side in sides:
            for code in codes:
                infinitive = _pool_infinitive(side, code)
                if infinitive and _conj_pool(code).verb_exists(infinitive):
                    return code, infinitive
    return None


def _card_verb_match(
    card: Card, lang_code: str | None = None
) -> tuple[str, str] | None:
    """Return (lang, normalized infinitive) for the pool matching this card.

    Either side may carry the verb (cards are free-form). See
    ``_card_scan_order`` for which pools are searched.
    """
    return _match_card_in(card, _card_scan_order(lang_code))


def _owned_infinitives(user_sub: str) -> set[tuple[str, str]]:
    """(lang, normalized infinitive) pairs already in the user's verb pool."""
    return {
        (v.lang, _normalize_infinitive(v.infinitive))
        for v in db.session.query(VerbCard).filter_by(user_sub=user_sub).all()
    }


def _importable_card_verbs(
    user_sub: str, cards: list[Card], lang_code: str | None = None
) -> list[tuple[Card, str, str]]:
    """Cards whose verb side is a pool infinitive the user doesn't own yet.

    Returns (card, lang, infinitive) tuples, de-duped by (lang, infinitive)
    (the first card carrying it wins) so the same verb appearing on two cards
    is only offered once. ``lang_code`` restricts matches to one pool (used on
    /<lang>/conjugate); None runs the automatic scan (used on /cards), which
    leaves out an opt-in language unless the session is learning it.
    """
    owned = _owned_infinitives(user_sub)
    seen: set[tuple[str, str]] = set()
    out: list[tuple[Card, str, str]] = []
    scan_order = _card_scan_order(lang_code)
    for card in cards:
        match = _match_card_in(card, scan_order)
        if match is None:
            continue
        if match not in owned and match not in seen:
            seen.add(match)
            out.append((card, match[0], match[1]))
    return out


def _verbs_missing_from_cards(
    verbs: list[VerbCard], cards: list[Card], lang_code: str
) -> list[VerbCard]:
    """One language's owned verbs whose infinitive isn't a side of any card."""
    card_sides = {
        _normalize_infinitive(side, lang_code)
        for card in cards
        for side in (card.front, card.back)
    }
    return [v for v in verbs if _normalize_infinitive(v.infinitive) not in card_sides]


def _importable_verb_for_card(user_sub: str, card: Card) -> tuple[str, str] | None:
    """The (lang, infinitive) a single card could add to conjugation, or None.

    Used by the JSON card API so the client can show the "verb" badge and
    "add to conjugation" button on a freshly created/edited card without a
    page reload. Returns None when the card isn't a verb or the user already
    owns it.
    """
    match = _card_verb_match(card)
    if match is None or _find_user_verb(user_sub, match[0], match[1]):
        return None
    return match


def _verb_sync_fields(user_sub: str, card: Card) -> dict:
    """JSON fields describing a card's importable verb (for the cards API)."""
    match = _importable_verb_for_card(user_sub, card)
    if match is None:
        return {"verb_infinitive": None, "verb_lang": None}
    return {"verb_infinitive": match[1], "verb_lang": match[0]}


# Practice-category buckets shared by the conjugate insights matrix. Mirrors the
# cards dashboard thresholds: unpracticed (no attempts), weak (<50%), needs work
# (50–80%). The strong bucket (≥80%) is intentionally omitted from the matrix.
CONJ_MATRIX_CATEGORIES = ("unpracticed", "weak", "needs_work")


def _conj_category(score: float | None) -> str | None:
    """Map a 0–1 accuracy (or None) onto a matrix category, or None if strong."""
    if score is None:
        return "unpracticed"
    if score < 0.5:
        return "weak"
    if score < 0.8:
        return "needs_work"
    return None


def _conj_tally(rows: list[ConjugationStat]) -> dict:
    """A tense's or a pronoun's figures, over its rows of `ConjugationStat`.

    The lifetime counts, and a score over the rows' recent windows put
    together, so a tense is "weak" by the measure a verb and a card are. The
    keys are the ones `progress_ring` reads, so an item renders as a card does.
    """
    recent = "".join(row.recent_results or "" for row in rows)
    return {
        "times_practiced": sum(row.times_practiced for row in rows),
        "times_correct": sum(row.times_correct for row in rows),
        "score": recent.count("1") / len(recent) if recent else None,
    }


def _weakest_first(items: list[dict]) -> list[dict]:
    """Lowest score first, unpractised counted as 0, as the cards list sorts
    (and the prioritized drill weighs); ties keep the configured order."""
    return sorted(
        items, key=lambda item: item["score"] if item["score"] is not None else 0.0
    )


def _conj_build_matrix(
    lang_code: str,
    verbs: list[VerbCard],
    by_tense: dict,
    by_person: dict,
    selected_tenses: list[str],
    selected_persons: list[int],
) -> list[dict]:
    """Build the insights matrix.

    The tenses row covers every tense in `by_tense`, ticked or not: counted
    over the ticked ones alone, "0 unpracticed" was true only of the tenses
    someone was about to practise anyway. The verbs row covers the user's whole
    verb list (verb scores are global: `ConjugationStat` isn't keyed by verb, so
    they can't be sliced per tense), and the pronouns row the *selected*
    persons, since leaving vosotros out is a choice. Each cell carries the recap
    parameters for a focused session, where the two "other" dimensions inherit
    the current selection.
    """
    sel_tenses = [t for t in selected_tenses if t in conj_tense_keys(lang_code)]
    sel_persons = list(selected_persons)

    def _empty_cells() -> dict:
        return {cat: [] for cat in CONJ_MATRIX_CATEGORIES}

    tense_members = _empty_cells()
    for key, tally in by_tense.items():
        cat = _conj_category(tally["score"])
        if cat is not None:
            tense_members[cat].append(key)

    verb_members = _empty_cells()
    for v in verbs:
        cat = _conj_category(v.score)
        if cat is not None:
            verb_members[cat].append(v.id)

    person_members = _empty_cells()
    for p in conj_persons(lang_code):
        if p["index"] not in sel_persons:
            continue
        cat = _conj_category(by_person[p["index"]]["score"])
        if cat is not None:
            person_members[cat].append(p["index"])

    def _cells(members: dict, *, tenses, verb_ids_for, persons_for) -> dict:
        out = {}
        for cat in CONJ_MATRIX_CATEGORIES:
            ids = members[cat]
            out[cat] = {
                "count": len(ids),
                "tenses": tenses(ids),
                "verb_ids": verb_ids_for(ids),
                "persons": persons_for(ids),
            }
        return out

    return [
        {
            "key": "tenses",
            "label": get_text("conjugate_stats_tenses"),
            "cells": _cells(
                tense_members,
                tenses=lambda ids: ids,
                verb_ids_for=lambda ids: [],
                persons_for=lambda ids: sel_persons,
            ),
        },
        {
            "key": "verbs",
            "label": get_text("conjugate_stats_verbs"),
            "cells": _cells(
                verb_members,
                tenses=lambda ids: sel_tenses,
                verb_ids_for=lambda ids: ids,
                persons_for=lambda ids: sel_persons,
            ),
        },
        {
            "key": "pronouns",
            "label": get_text("conjugate_stats_pronouns"),
            "cells": _cells(
                person_members,
                tenses=lambda ids: sel_tenses,
                verb_ids_for=lambda ids: [],
                persons_for=lambda ids: ids,
            ),
        },
    ]


def _build_conjugate_dashboard_stats(
    user_sub: str, verbs: list[VerbCard], lang_code: str
) -> dict:
    """Insights for the /conjugate dashboard, rendered as a matrix of
    dimensions (tenses, verbs, pronouns) × categories (unpracticed, weak,
    needs work).

    Tenses are counted and listed whatever is ticked in the practice form, so
    the insights can't hide one nobody has ticked; those never practised are
    `untried_tenses`, the list below the box, in the configured order (by
    usefulness). The form still decides what a recap of verbs or pronouns asks,
    and whether vosotros counts: the server renders the matrix for the form's
    defaults (the `default_on` tenses, vosotros off), and `conjugate.js` redraws
    it as they change, from the aggregates and verb list emitted as JSON.

    Verbs are scored from `VerbCard`; tenses and pronouns are aggregated from
    `ConjugationStat` rows (per user/lang/tense/person), and like a verb (and a
    card) they are scored on recent attempts, so all three rows of the matrix
    mean the same thing by "weak".

    Below the matrix, each practised tense and each selected pronoun is listed
    with its score ring, weakest first, as the cards dashboard lists its cards:
    the matrix counts them, the lists name them. Verbs aren't listed again
    there, since the verb list below carries their rings and sorts by score.
    """
    total_attempts = sum(v.times_practiced for v in verbs)
    total_correct = sum(v.times_correct for v in verbs)
    overall_accuracy = total_correct / total_attempts if total_attempts else None

    stats_rows = (
        db.session.query(ConjugationStat)
        .filter_by(user_sub=user_sub, lang=lang_code)
        .all()
    )
    rows_by_tense: dict[str, list[ConjugationStat]] = {}
    rows_by_person: dict[int, list[ConjugationStat]] = {}
    for row in stats_rows:
        rows_by_tense.setdefault(row.tense_key, []).append(row)
        rows_by_person.setdefault(row.person_index, []).append(row)
    default_persons = [p["index"] for p in conj_persons(lang_code) if not p["optional"]]
    # A tense none of the user's verbs has a form in ("can" has no continuous)
    # isn't theirs to practise, unless they already have, with other verbs.
    offered_tenses = [
        t
        for t in conj_tenses(lang_code)
        if t["key"] in rows_by_tense
        or _conj_selection_has_question(lang_code, verbs, [t["key"]], default_persons)
    ]
    by_tense = {
        t["key"]: _conj_tally(rows_by_tense.get(t["key"], [])) for t in offered_tenses
    }
    by_person = {
        p["index"]: _conj_tally(rows_by_person.get(p["index"], []))
        for p in conj_persons(lang_code)
    }
    tense_items = [
        {
            "key": t["key"],
            # The checklist's two names: the language's own, then English.
            "label": t.get("label_native") or t["label_en"],
            "sublabel": t["label_en"] if t.get("label_native") else "",
            **by_tense[t["key"]],
        }
        for t in offered_tenses
    ]
    person_items = [
        {
            "index": p["index"],
            "optional": p["optional"],
            "label": p["label"],
            **by_person[p["index"]],
        }
        for p in conj_persons(lang_code)
    ]

    # Initial selection mirrors the practice form's defaults.
    default_tenses = [t["key"] for t in conj_tenses(lang_code) if t["default_on"]]
    matrix = _conj_build_matrix(
        lang_code, verbs, by_tense, by_person, default_tenses, default_persons
    )

    # Client-side payload: full per-tense / per-person aggregates plus the verb
    # list, so conjugate.js can rebuild the matrix for any selection.
    data = {
        "categories": list(CONJ_MATRIX_CATEGORIES),
        "category_labels": {
            "unpracticed": get_text("cards_dashboard_bucket_unpracticed"),
            "weak": get_text("cards_dashboard_weak"),
            "needs_work": get_text("cards_dashboard_top_weak"),
        },
        "dimension_labels": {
            "tenses": get_text("conjugate_stats_tenses"),
            "verbs": get_text("conjugate_stats_verbs"),
            "pronouns": get_text("conjugate_stats_pronouns"),
        },
        "recap_label": get_text("cards_dashboard_recap_btn"),
        "start_url": url_for("conjugate_practice_start", lang_code=lang_code),
        "default_count": CONJ_QUESTIONS_DEFAULT,
        "tenses": tense_items,
        "persons": person_items,
        "verbs": [
            {
                "id": v.id,
                "score": v.score,
                "practiced": v.times_practiced,
                "correct": v.times_correct,
            }
            for v in verbs
        ],
    }
    data_json = json.dumps(data).replace("</", "<\\/")

    return {
        "total_verbs": len(verbs),
        "total_attempts": total_attempts,
        "total_correct": total_correct,
        "overall_accuracy": overall_accuracy,
        "matrix": matrix,
        "matrix_categories": list(CONJ_MATRIX_CATEGORIES),
        "tense_scores": _weakest_first(
            [t for t in tense_items if t["score"] is not None]
        ),
        "untried_tenses": [t for t in tense_items if t["score"] is None],
        "person_scores": _weakest_first(
            [p for p in person_items if p["index"] in default_persons]
        ),
        "data_json": data_json,
    }


def _require_conjugation_lang(lang_code: str) -> None:
    """404 for a language that has no verb-conjugation practice section."""
    if lang_code not in get_languages_with_conjugation():
        from flask import abort

        abort(404)


@app.route("/<lang_code>/conjugate")
@login_required
def conjugate(lang_code):
    """Manage page: add verbs (autocomplete) + practice settings + start."""
    _require_conjugation_lang(lang_code)
    verbs = _user_verbs(lang_code)
    # The back link follows the page's own language, not the session's learn
    # language — a German conjugation page must not point at the Spanish
    # overview. Every conjugation language is a ready numbers language.
    practice_numbers_url = url_for("mode_selection", lang_code=lang_code)
    practice_numbers_label = get_text(
        "cards_practice_numbers_btn", learn_language=lang_code
    )
    dashboard = _build_conjugate_dashboard_stats(_current_user_sub(), verbs, lang_code)
    user_sub = _current_user_sub()
    user_cards = db.session.query(Card).filter_by(user_sub=user_sub).all()
    card_import_count = len(_importable_card_verbs(user_sub, user_cards, lang_code))
    missing = _verbs_missing_from_cards(verbs, user_cards, lang_code)
    missing_infinitives = {v.infinitive for v in missing}
    missing_in_cards_json = json.dumps(
        [{"infinitive": v.infinitive} for v in missing]
    ).replace("</", "<\\/")
    return render_template(
        "conjugate.html",
        user=session["user"],
        lang_code=lang_code,
        verbs=verbs,
        tenses=conj_tenses(lang_code),
        persons=conj_persons(lang_code),
        optional_person_index=conj_optional_person_index(lang_code),
        default_count=CONJ_QUESTIONS_DEFAULT,
        practice_numbers_url=practice_numbers_url,
        practice_numbers_label=practice_numbers_label,
        dashboard=dashboard,
        get_text=get_text,
        conj_text=lambda key: _conj_text(key, lang_code),
        card_import_count=card_import_count,
        missing_in_cards_count=len(missing),
        missing_in_cards_json=missing_in_cards_json,
        missing_infinitives=missing_infinitives,
        has_conjugation_materials=lang_code
        in get_languages_with_conjugation_materials(),
    )


def _requested_conjugation_lang(value: str | None) -> str:
    """Validate a lang parameter on the un-namespaced /api/verbs* endpoints.

    Missing/unknown values fall back to "es" (the only pool that existed before
    the endpoints grew a lang parameter, so older clients keep working).
    """
    if value in get_languages_with_conjugation():
        return value
    return DEFAULT_CONJUGATION_LANG


@app.route("/api/verbs/search")
@login_required
def api_verbs_search():
    """Autocomplete: pool infinitives starting with ?q=, excluding owned verbs."""
    lang_code = _requested_conjugation_lang(request.args.get("lang"))
    query = _normalize_infinitive(request.args.get("q"), lang_code)
    if not query:
        return jsonify({"ok": True, "results": []})
    owned = {_normalize_infinitive(v.infinitive) for v in _user_verbs(lang_code)}
    results = _conj_pool(lang_code).search_verbs(query, limit=8, exclude=owned)
    return jsonify({"ok": True, "results": results})


@app.route("/api/verbs", methods=["POST"])
@login_required
def api_verbs_create():
    """Add a verb. Rejects verbs not in the global pool with an 'unsupported' flag."""
    payload = request.get_json(silent=True) or {}
    lang_code = _requested_conjugation_lang(payload.get("lang"))
    infinitive = _normalize_infinitive(payload.get("infinitive"), lang_code)
    if not infinitive:
        return jsonify(
            {"ok": False, "error": get_text("conjugate_flash_verb_required")}
        ), 400
    if not _conj_pool(lang_code).verb_exists(infinitive):
        return jsonify(
            {
                "ok": False,
                "unsupported": True,
                "error": _conj_text("conjugate_flash_unsupported", lang_code).format(
                    infinitive
                ),
            }
        ), 400
    user_sub = _current_user_sub()
    existing = _find_user_verb(user_sub, lang_code, infinitive)
    if existing is not None:
        return jsonify({"ok": True, "duplicate": True, "verb": existing.to_dict()})
    verb = VerbCard(user_sub=user_sub, lang=lang_code, infinitive=infinitive)
    db.session.add(verb)
    db.session.commit()
    return jsonify({"ok": True, "verb": verb.to_dict()})


@app.route("/<lang_code>/conjugate/add", methods=["POST"])
@login_required
def conjugate_verb_add(lang_code):
    """Form fallback for adding a verb (no-JS path, and the JS error fallback).

    Mirrors the cards `/cards` POST route: reads the form field, flashes, and
    redirects back to /<lang>/conjugate. The JS add flow uses the JSON `/api/verbs`.
    """
    _require_conjugation_lang(lang_code)
    infinitive = _normalize_infinitive(request.form.get("infinitive"), lang_code)
    if not infinitive:
        flash(get_text("conjugate_flash_verb_required"), "error")
        return redirect(url_for("conjugate", lang_code=lang_code))
    if not _conj_pool(lang_code).verb_exists(infinitive):
        flash(
            _conj_text("conjugate_flash_unsupported", lang_code).format(infinitive),
            "error",
        )
        return redirect(url_for("conjugate", lang_code=lang_code))
    user_sub = _current_user_sub()
    if _find_user_verb(user_sub, lang_code, infinitive) is not None:
        flash(get_text("conjugate_flash_verb_duplicate"), "info")
        return redirect(url_for("conjugate", lang_code=lang_code))
    verb = VerbCard(user_sub=user_sub, lang=lang_code, infinitive=infinitive)
    db.session.add(verb)
    db.session.commit()
    flash(get_text("conjugate_flash_verb_added"), "success")
    return redirect(url_for("conjugate", lang_code=lang_code))


def _card_import_candidates(lang_filter: str | None) -> list[tuple[Card, str, str]]:
    """The current user's importable card verbs, for the import endpoints."""
    if lang_filter is not None and lang_filter not in get_languages_with_conjugation():
        lang_filter = DEFAULT_CONJUGATION_LANG
    user_sub = _current_user_sub()
    cards = db.session.query(Card).filter_by(user_sub=user_sub).all()
    return _importable_card_verbs(user_sub, cards, lang_filter)


@app.route("/api/verbs/import-from-cards")
@login_required
def api_verbs_import_candidates():
    """The checklist shown before an import: each verb with the card it came from.

    A word on a card can be spelled like a verb without being one ("Land /
    country"), and only the person who wrote the card can tell.
    """
    candidates = _card_import_candidates(request.args.get("lang"))
    return jsonify(
        {
            "ok": True,
            "verbs": [
                {
                    "lang": verb_lang,
                    "infinitive": infinitive,
                    "front": card.front,
                    "back": card.back,
                }
                for card, verb_lang, infinitive in candidates
            ],
        }
    )


@app.route("/api/verbs/import-from-cards", methods=["POST"])
@login_required
def api_verbs_import_from_cards():
    """Add index-card verbs (front/back in a pool) not already owned.

    An optional `lang` in the JSON payload restricts the import to one pool
    (the /<lang>/conjugate page passes its own language); without it, the
    automatic scan decides (the /cards page's button, see `_card_scan_order`).
    An optional `verbs` list of {lang, infinitive} keeps only those candidates,
    which is how the checklist's unticked rows stay out; anything in it that
    isn't a candidate is ignored.
    """
    payload = request.get_json(silent=True) or {}
    candidates = _card_import_candidates(payload.get("lang"))
    chosen = payload.get("verbs")
    if isinstance(chosen, list):
        picked = {
            (str(item.get("lang")), str(item.get("infinitive")))
            for item in chosen
            if isinstance(item, dict)
        }
    else:
        picked = None
    user_sub = _current_user_sub()
    added = []
    for _card, verb_lang, infinitive in candidates:
        if picked is not None and (verb_lang, infinitive) not in picked:
            continue
        verb = VerbCard(user_sub=user_sub, lang=verb_lang, infinitive=infinitive)
        db.session.add(verb)
        added.append(verb)
    if added:
        db.session.commit()
    return jsonify(
        {
            "ok": True,
            "added": len(added),
            "remaining": len(candidates) - len(added),
            "verbs": [v.to_dict() for v in added],
        }
    )


@app.route("/api/verbs/<int:verb_id>", methods=["DELETE"])
@login_required
def api_verbs_delete(verb_id: int):
    verb = _user_verb_or_404(verb_id)
    db.session.delete(verb)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/<lang_code>/conjugate/<int:verb_id>/delete", methods=["POST"])
@login_required
def conjugate_verb_delete(lang_code, verb_id: int):
    """Form fallback for deleting a verb (no-JS path)."""
    _require_conjugation_lang(lang_code)
    verb = _user_verb_or_404(verb_id)
    db.session.delete(verb)
    db.session.commit()
    flash(get_text("conjugate_flash_verb_deleted"), "info")
    return redirect(url_for("conjugate", lang_code=lang_code))


def _form_available(
    lang_code: str, infinitive: str, tense_key: str, person_index: int
) -> str | None:
    """Return the conjugated form for a verb/tense/person, or None if absent."""
    forms = _conj_pool(lang_code).get_verb_forms(infinitive)
    if not forms:
        return None
    tense_forms = forms.get(tense_key)
    if not tense_forms or person_index >= len(tense_forms):
        return None
    return tense_forms[person_index]


def _build_conjugation_hint(
    lang_code: str,
    tense_key: str,
    person_index: int,
    ui_lang: str = "en",
    infinitive: str | None = None,
) -> dict:
    """Build the practice "Hint" excerpt for a (tense, pronoun) prompt.

    Shows the tense's regular pattern via the language's model verbs (one per
    conjugation group) with the prompted pronoun's row flagged, plus a one-line
    blurb. Forms come straight from the committed global pool, so no answer is
    leaked (unless the verb under test is itself a model verb, which just shows
    the pattern). A verb that doesn't follow the tense's pattern (``infinitive``
    has an override, e.g. a modal) gets its own blurb and no table, since the
    table would teach the very thing the verb doesn't do.
    """
    override = tense_hint_override(lang_code, tense_key, infinitive)
    if override:
        return {"blurb": override, "persons": [], "models": []}
    pool = _conj_pool(lang_code)
    models = []
    for model_verb in conj_hint_model_verbs(lang_code):
        forms = pool.get_verb_forms(model_verb) or {}
        models.append(
            {
                "infinitive": model_verb,
                "forms": list(forms.get(tense_key) or []),
            }
        )
    persons = [
        {
            "label": person_label(lang_code, p["index"]),
            "highlight": p["index"] == person_index,
        }
        for p in conj_persons(lang_code)
    ]
    return {
        "blurb": tense_hint(lang_code, tense_key, ui_lang),
        "persons": persons,
        "models": models,
    }


def _record_conjugation_stat(
    user_sub: str, lang_code: str, tense_key: str, person_index: int, correct: bool
) -> None:
    """Upsert the per-(lang, tense, person) tally behind the insights and the
    prioritized drill's choice of tense and person."""
    stat = (
        db.session.query(ConjugationStat)
        .filter_by(
            user_sub=user_sub,
            lang=lang_code,
            tense_key=tense_key,
            person_index=person_index,
        )
        .first()
    )
    if stat is None:
        stat = ConjugationStat(
            user_sub=user_sub,
            lang=lang_code,
            tense_key=tense_key,
            person_index=person_index,
            times_practiced=0,
            times_correct=0,
        )
        db.session.add(stat)
    stat.times_practiced += 1
    if correct:
        stat.times_correct += 1
    stat.record_attempt(correct)


def _conjugation_stats_by_cell(
    user_sub: str, lang_code: str
) -> dict[tuple[str, int], ConjugationStat]:
    """One user's tallies in one language, keyed by (tense key, person index)."""
    return {
        (row.tense_key, row.person_index): row
        for row in db.session.query(ConjugationStat)
        .filter_by(user_sub=user_sub, lang=lang_code)
        .all()
    }


def _pick_weighted_cell(
    options: list[tuple[str, int]], stats: dict[tuple[str, int], ConjugationStat]
) -> tuple[str, int]:
    """Pick a (tense, person) the way `_pick_weighted_card` picks a verb.

    A cell's tally spans every verb (it is the tense's endings, not one
    verb's), so a weak "preterite, tú" comes up more often whichever verb
    was drawn, and one never asked weighs most until it has been.
    """
    weights = [_priority_weight(stats.get(option)) for option in options]
    return secrets.SystemRandom().choices(options, weights=weights, k=1)[0]


def _conj_selection_has_question(
    lang_code: str, verbs: list[VerbCard], tenses: list[str], persons: list[int]
) -> bool:
    """True if any (verb, tense, person) in the selection has a form to ask for."""
    return any(
        _form_available(lang_code, verb.infinitive, tense_key, person_index) is not None
        for verb in verbs
        for tense_key in tenses
        for person_index in persons
    )


@app.route("/<lang_code>/conjugate/practice/start", methods=["POST"])
@login_required
def conjugate_practice_start(lang_code):
    """Initialize a conjugation practice session and redirect to the first prompt."""
    _require_conjugation_lang(lang_code)
    selected_tenses = [
        t for t in request.form.getlist("tenses") if t in conj_tense_keys(lang_code)
    ]
    include_vosotros = request.form.get("include_vosotros") in ("1", "true", "on")
    # An explicit `persons` list (used by the insights-matrix recap buttons)
    # overrides the optional-person-toggle default. Values are validated
    # against the known person slots.
    valid_person_indices = {p["index"] for p in conj_persons(lang_code)}
    explicit_persons = []
    for raw in request.form.getlist("persons"):
        try:
            idx = int(raw)
        except (TypeError, ValueError):
            continue
        if idx in valid_person_indices:
            explicit_persons.append(idx)
    if explicit_persons:
        persons = sorted(set(explicit_persons))
    else:
        # The optional slot (Spanish vosotros; German has none) is included
        # only when the toggle is on.
        optional_index = conj_optional_person_index(lang_code)
        persons = [
            p["index"]
            for p in conj_persons(lang_code)
            if p["index"] != optional_index or include_vosotros
        ]
    # An explicit `verb_ids` list (also from recap buttons) restricts the verb
    # pool to those verbs; empty means all of the user's verbs.
    verb_ids = []
    for raw in request.form.getlist("verb_ids"):
        try:
            verb_ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    difficulty = request.form.get("difficulty", "advanced")
    if difficulty not in ("advanced", "hardcore"):
        difficulty = "advanced"
    sampling_mode = request.form.get("sampling_mode", "prioritized")
    if sampling_mode not in ("random", "prioritized"):
        sampling_mode = "prioritized"
    reveal_mode = request.form.get("reveal_mode", "type")
    if reveal_mode not in ("type", "click"):
        reveal_mode = "type"
    try:
        count = int(request.form.get("count", CONJ_QUESTIONS_DEFAULT))
    except (TypeError, ValueError):
        count = CONJ_QUESTIONS_DEFAULT
    count = max(1, min(count, 100))

    user_verbs = _user_verbs(lang_code)
    if not user_verbs:
        flash(get_text("conjugate_flash_need_verbs"), "info")
        return redirect(url_for("conjugate", lang_code=lang_code))
    if not selected_tenses:
        flash(get_text("conjugate_flash_need_tenses"), "info")
        return redirect(url_for("conjugate", lang_code=lang_code))
    # If a recap restricted the verb pool, drop ids the user doesn't own and
    # fall back to "need verbs" if nothing is left.
    if verb_ids:
        owned_ids = {v.id for v in user_verbs}
        verb_ids = [vid for vid in verb_ids if vid in owned_ids]
        if not verb_ids:
            flash(get_text("conjugate_flash_need_verbs"), "info")
            return redirect(url_for("conjugate", lang_code=lang_code))
    # Not every verb has every tense ("know" has no continuous), so a selection
    # can be well-formed and still ask nothing. Say so here; the drill would
    # otherwise go straight to a 0 / 0 results page.
    session_verbs = (
        [v for v in user_verbs if v.id in verb_ids] if verb_ids else user_verbs
    )
    if not _conj_selection_has_question(
        lang_code, session_verbs, selected_tenses, persons
    ):
        flash(get_text("conjugate_flash_no_questions"), "info")
        return redirect(url_for("conjugate", lang_code=lang_code))

    session["conjugate_practice"] = {
        "lang": lang_code,
        "tenses": selected_tenses,
        "persons": persons,
        "verb_ids": verb_ids,
        "difficulty": difficulty,
        "sampling_mode": sampling_mode,
        "reveal_mode": reveal_mode,
        "count": count,
        "asked": [],
        "score": 0,
        "total": 0,
        "current": None,
        "current_revealed": False,
    }
    # Another drill: the last challenge result page closes, as it does when a
    # number drill starts (_seed_quiz_session() clears the whole session).
    session.pop("challenge_last", None)
    return redirect(url_for("conjugate_practice", lang_code=lang_code))


def _get_conjugate_state(lang_code: str | None = None) -> dict | None:
    """The active practice state; None when absent or started for another language."""
    state = session.get("conjugate_practice")
    if state is None:
        return None
    if (
        lang_code is not None
        and state.get("lang", DEFAULT_CONJUGATION_LANG) != lang_code
    ):
        return None
    return state


def _save_conjugate_state(state: dict) -> None:
    session["conjugate_practice"] = state
    session.modified = True


def _conj_asked_key(
    tenses: list[str], verb_id: int, tense_key: str, person_index: int
) -> str:
    """Compact key for the per-session ``asked`` set.

    Uses the tense's *index* within the session's selected tenses rather than the
    full tense key (which can be ~40 chars, e.g. ``indicativo/
    pretérito-perfecto-compuesto``). The state lives in the signed-cookie
    session, so keeping each key to a few characters keeps the asked list well
    under the ~4 KB cookie limit even at the maximum question count.
    """
    return f"{verb_id}:{tenses.index(tense_key)}:{person_index}"


def _conj_acceptable_answers(lang_code: str, current: dict) -> list[str]:
    """Every spelling accepted for the current conjugation question."""
    return _conj_accepted_forms(
        lang_code,
        current["infinitive"],
        current["tense_key"],
        current["person_index"],
        current["correct_answer"],
    )


def _conj_accepted_forms(
    lang_code: str, infinitive: str, tense_key: str, person_index: int, form: str
) -> list[str]:
    """Every spelling accepted for one cell of a verb's table, `form` first.

    Shared by the drill and the cheat sheet's self-test, so the two can't
    disagree about what counts as right.

    The German Sie-imperative is stored with its obligatory inverted pronoun
    ("gehen Sie", "stehen Sie auf") since that's the grammatically complete
    form, but every other cell expects just the verb form — so accept the
    pronoun-less variant too. A pool may store one form per cell where usage has
    two (British "learnt", "learned"); it lists the others beside it.
    """
    answers = [form]
    if lang_code == "de" and tense_key == "imperativ" and person_index == 5:
        bare = " ".join(w for w in form.split() if w != "Sie")
        if bare:
            answers.append(bare)
    answers.extend(_conj_pool(lang_code).get_form_variants(infinitive, tense_key, form))
    return answers


def _load_next_conjugation(state: dict) -> dict | None:
    """Pick the next unasked (verb, tense, person) question; advance state.

    Samples a verb, then an available tense+person for that verb that hasn't
    been asked. In prioritized mode both draws lean toward what is weak,
    unpractised or long unseen: the verb by its own score, the tense+person by
    its tally across all verbs. Two draws rather than one over every triple,
    so a verb's chance doesn't grow with how many tenses it has a form in.
    Verbs whose questions are all exhausted are dropped and another is tried.
    A friend's verb challenge asks its planned questions instead.
    """
    if state.get("challenge"):
        return _load_next_challenge_conjugation(state)
    lang_code = state.get("lang", DEFAULT_CONJUGATION_LANG)
    asked = set(state.get("asked", []))
    verbs = _user_verbs(lang_code)
    verb_ids = state.get("verb_ids")
    if verb_ids:
        allowed = set(verb_ids)
        verbs = [v for v in verbs if v.id in allowed]
    tenses = state["tenses"]
    persons = state["persons"]

    # Verbs that still have at least one unasked, non-null question.
    def open_questions(verb: VerbCard) -> list[tuple[str, int]]:
        out = []
        for tense_key in tenses:
            for person_index in persons:
                key = _conj_asked_key(tenses, verb.id, tense_key, person_index)
                if key in asked:
                    continue
                if (
                    _form_available(lang_code, verb.infinitive, tense_key, person_index)
                    is None
                ):
                    continue
                out.append((tense_key, person_index))
        return out

    candidates = [v for v in verbs if open_questions(v)]
    if not candidates:
        return None
    if state.get("sampling_mode") == "prioritized":
        verb = _pick_weighted_card(candidates)
        tense_key, person_index = _pick_weighted_cell(
            open_questions(verb),
            _conjugation_stats_by_cell(_current_user_sub(), lang_code),
        )
    else:
        verb = candidates[secrets.randbelow(len(candidates))]
        options = open_questions(verb)
        tense_key, person_index = options[secrets.randbelow(len(options))]
    correct = _form_available(lang_code, verb.infinitive, tense_key, person_index)
    current = {
        "verb_id": verb.id,
        "infinitive": verb.infinitive,
        "tense_key": tense_key,
        "person_index": person_index,
        "correct_answer": correct,
    }
    state["current"] = current
    state["current_revealed"] = False
    return current


def _load_next_challenge_conjugation(state: dict) -> dict | None:
    """A verb challenge's next question: the planned one for this many answers.

    Indexed by `total` (questions answered or revealed), which every way of
    clearing a question advances, so none is skipped or asked twice. The
    player's own copy of the verb, if they have one, is what the attempt is
    recorded on; the verb itself always comes from the token.
    """
    running = state.get("challenge") or {}
    ch = challenge.Challenge.decode(running.get("token"), app.secret_key)
    plan = _verb_challenge_plan(ch)
    index = state.get("total", 0)
    if plan is None or index >= len(plan):
        return None
    infinitive, tense_key, person_index = plan[index]
    owned = None
    if "user" in session:
        owned = _find_user_verb(_current_user_sub(), ch.lang, infinitive)
    current = {
        "verb_id": owned.id if owned else None,
        "infinitive": infinitive,
        "tense_key": tense_key,
        "person_index": person_index,
        "correct_answer": _form_available(ch.lang, infinitive, tense_key, person_index),
    }
    state["current"] = current
    state["current_revealed"] = False
    return current


def _conjugate_question_view(state: dict, current: dict, lang_code: str):
    """Render the practice page for the current question."""
    difficulty = state.get("difficulty", "advanced")
    revealed = bool(state.get("current_revealed"))
    correct = current["correct_answer"]
    ui_lang = session.get("language", DEFAULT_UI_LANGUAGE)
    # The pattern hint is an advanced-mode aid only; hardcore stays no-help.
    # A challenge offers none: its half point would make scores incomparable.
    hint = (
        _build_conjugation_hint(
            lang_code,
            current["tense_key"],
            current["person_index"],
            ui_lang,
            infinitive=current["infinitive"],
        )
        if (difficulty != "hardcore" and not revealed and not state.get("challenge"))
        else None
    )
    return render_template(
        "conjugate_practice.html",
        user=session.get("user"),
        lang_code=lang_code,
        infinitive=current["infinitive"],
        pronoun=person_label(lang_code, current["person_index"]),
        tense_label=tense_label(
            lang_code, current["tense_key"], ui_lang, infinitive=current["infinitive"]
        ),
        correct_answer=correct if revealed else None,
        # The hardcore client checks an answer itself, and the reveal-retype gate
        # does too; neither may turn away a form the server would accept.
        accepted_answers=_conj_acceptable_answers(lang_code, current)
        if (revealed or difficulty == "hardcore")
        else [],
        difficulty=difficulty,
        revealed=revealed,
        hint=hint,
        reveal_mode=state.get("reveal_mode", "type"),
        score=state["score"],
        total=state["total"],
        max_questions=state.get("count", CONJ_QUESTIONS_DEFAULT),
        get_text=get_text,
    )


@app.route("/<lang_code>/conjugate/practice", methods=["GET", "POST"])
@login_or_verb_challenge_required
def conjugate_practice(lang_code):
    """Show the current conjugation question or process an answer/reveal."""
    _require_conjugation_lang(lang_code)
    state = _get_conjugate_state(lang_code)
    if state is None:
        return redirect(url_for("conjugate", lang_code=lang_code))

    if request.method == "POST":
        current = state.get("current")
        if not current:
            return redirect(url_for("conjugate_practice", lang_code=lang_code))
        # A challenge question on a verb the player doesn't have (or a player
        # without an account) has no verb_id, and records nothing.
        verb_id = current.get("verb_id")
        verb = db.session.get(VerbCard, verb_id) if verb_id else None
        owns_verb = (
            verb is not None
            and "user" in session
            and verb.user_sub == _current_user_sub()
        )
        correct_answer = current["correct_answer"]

        if "reveal" in request.form:
            state["total"] += 1
            if owns_verb:
                verb.times_practiced += 1
                verb.record_attempt(False)
                _record_conjugation_stat(
                    verb.user_sub,
                    lang_code,
                    current["tense_key"],
                    current["person_index"],
                    False,
                )
                db.session.commit()
            state["current_revealed"] = True
            _save_conjugate_state(state)
            return redirect(url_for("conjugate_practice", lang_code=lang_code))

        if "next" in request.form:
            # Type-to-continue: in "type" reveal mode the user must retype the
            # shown answer before advancing (client enforces too; never trust it).
            if state.get("reveal_mode", "type") == "type":
                user_answer = (request.form.get("answer") or "").strip()
                acceptable = _conj_acceptable_answers(lang_code, current)
                if not (
                    user_answer
                    and any(
                        quiz_logic.check_answer_advanced(user_answer, a)
                        for a in acceptable
                    )
                ):
                    return redirect(url_for("conjugate_practice", lang_code=lang_code))
            state["asked"].append(
                _conj_asked_key(
                    state["tenses"],
                    current["verb_id"],
                    current["tense_key"],
                    current["person_index"],
                )
            )
            state["current"] = None
            state["current_revealed"] = False
            _save_conjugate_state(state)
            return redirect(url_for("conjugate_practice", lang_code=lang_code))

        # A revealed question has already recorded its (wrong) attempt; only a
        # `next` advances it. Ignore a stray answer POST so it can't be counted
        # twice (the reveal-retype form must submit with `next`).
        if state.get("current_revealed"):
            return redirect(url_for("conjugate_practice", lang_code=lang_code))

        # A hint is an advanced-mode aid; a correct answer after one earns half a
        # point and still counts as a miss for mastery tracking.
        hint_used = (
            state.get("difficulty") == "advanced"
            and not state.get("challenge")
            and request.form.get("hint_used") == "1"
        )
        user_answer = (request.form.get("answer") or "").strip()
        acceptable = _conj_acceptable_answers(lang_code, current)
        if user_answer and any(
            quiz_logic.check_answer_advanced(user_answer, a) for a in acceptable
        ):
            state["total"] += 1
            if hint_used:
                state["score"] += 0.5
                if owns_verb:
                    verb.times_practiced += 1
                    verb.record_attempt(False)
                    _record_conjugation_stat(
                        verb.user_sub,
                        lang_code,
                        current["tense_key"],
                        current["person_index"],
                        False,
                    )
                    db.session.commit()
                flash(get_text("conjugate_flash_correct_hint"), "success")
            else:
                state["score"] += 1
                if owns_verb:
                    verb.times_practiced += 1
                    verb.times_correct += 1
                    verb.record_attempt(True)
                    _record_conjugation_stat(
                        verb.user_sub,
                        lang_code,
                        current["tense_key"],
                        current["person_index"],
                        True,
                    )
                    db.session.commit()
                flash(get_text("cards_flash_correct"), "success")
        else:
            flash(
                get_text("cards_flash_incorrect").format(correct_answer),
                "error",
            )
            state["total"] += 1
            if owns_verb:
                verb.times_practiced += 1
                verb.record_attempt(False)
                _record_conjugation_stat(
                    verb.user_sub,
                    lang_code,
                    current["tense_key"],
                    current["person_index"],
                    False,
                )
                db.session.commit()
        state["asked"].append(
            _conj_asked_key(
                state["tenses"],
                current["verb_id"],
                current["tense_key"],
                current["person_index"],
            )
        )
        state["current"] = None
        _save_conjugate_state(state)
        return redirect(url_for("conjugate_practice", lang_code=lang_code))

    # GET: render current question, or load the next one.
    count = state.get("count", CONJ_QUESTIONS_DEFAULT)
    if state.get("current") is None:
        if state["total"] >= count:
            return redirect(url_for("conjugate_practice_results", lang_code=lang_code))
        nxt = _load_next_conjugation(state)
        if nxt is None:
            _save_conjugate_state(state)
            return redirect(url_for("conjugate_practice_results", lang_code=lang_code))
        _save_conjugate_state(state)
        current = nxt
    else:
        current = state["current"]
    return _conjugate_question_view(state, current, lang_code)


@app.route("/<lang_code>/conjugate/practice/results")
@login_or_verb_challenge_required
def conjugate_practice_results(lang_code):
    """Show the final conjugation score and clear session state."""
    _require_conjugation_lang(lang_code)
    state = _get_conjugate_state(lang_code)
    if state is None:
        # No session, or one started for another language — leave that one alone.
        return redirect(url_for("conjugate", lang_code=lang_code))
    if state.get("challenge"):
        # A friend's verb challenge ends on its own page, with a link to send,
        # whether it was finished or cut short with Exit.
        return _finish_verb_challenge(state)
    state = session.pop("conjugate_practice")
    score = state.get("score", 0)
    total = state.get("total", 0)
    percentage = (score / total * 100) if total else 0
    return render_template(
        "conjugate_results.html",
        user=session["user"],
        lang_code=lang_code,
        score=score,
        total=total,
        percentage=percentage,
        has_conjugation_materials=lang_code
        in get_languages_with_conjugation_materials(),
        # Settings echoed back so "Try Again" can restart the same session.
        practice_settings={
            "tenses": state.get("tenses", []),
            "persons": state.get("persons", []),
            "verb_ids": state.get("verb_ids", []),
            "difficulty": state.get("difficulty", "advanced"),
            "sampling_mode": state.get("sampling_mode", "prioritized"),
            "reveal_mode": state.get("reveal_mode", "type"),
            "count": state.get("count", CONJ_QUESTIONS_DEFAULT),
        },
        get_text=get_text,
        conj_text=lambda key: _conj_text(key, lang_code),
    )


@app.route("/api/conjugate/validate", methods=["POST"])
@login_or_verb_challenge_required
def conjugate_validate_api():
    """Live word-by-word validation for the current conjugation question."""
    state = _get_conjugate_state()
    current = state.get("current") if state else None
    if not current:
        return jsonify({"error": "No active conjugation question"}), 400
    if state.get("difficulty") == "hardcore":
        return jsonify({"error": "Validation disabled in hardcore mode"}), 400
    user_input = (request.json or {}).get("input", "")
    # `lang_code="es"` forces the word_based strategy regardless of the
    # session's conjugation language — right for conjugated forms too ("de"
    # would select the compound-number decomposer, which only fits numbers).
    acceptable = _conj_acceptable_answers(
        state.get("lang", DEFAULT_CONJUGATION_LANG), current
    )
    results = [
        quiz_logic.validate_partial_answer(user_input, a, "es") for a in acceptable
    ]
    return jsonify(_pick_best_validation(results))


@app.route("/favicon.ico")
def favicon():
    """The icon at the address browsers try unprompted, as for a PDF's tab."""
    return app.send_static_file("favicon.ico")


@app.route("/robots.txt")
def robots_txt():
    """Serve robots.txt for search engine crawlers."""
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /api/",
        "Disallow: /set_language/",
        "Disallow: /restart",
        "Disallow: /*/quiz/",
        "Disallow: /*/results",
        "Disallow: /*/start",
        "Disallow: /login",
        "Disallow: /callback",
        "Disallow: /logout",
        "Disallow: /cards",
        "Disallow: /cards/",
        "Disallow: /cards/import/",
        "Disallow: /*/conjugate",
        "Disallow: /*/conjugate/",
        "",
        f"Sitemap: {SITE_URL.rstrip('/')}/sitemap.xml",
    ]
    return Response("\n".join(lines), mimetype="text/plain")


def _sitemap_pages():
    """(path, endpoint, lang_code) for every page search engines are pointed at."""
    pages = [("/", "index", None)]
    for lang_code, lang_info in AVAILABLE_LANGUAGES.items():
        if lang_info.get("ready"):
            pages.append((f"/{lang_code}", "mode_selection", lang_code))
            # The practice config screen, like the listening one below. A drill
            # it starts (a parameterised URL, noindex) is not a page.
            pages.append((f"/{lang_code}/numbers", "number_modes", lang_code))
            # The worksheet setup form (no params) is a real landing page.
            pages.append((f"/{lang_code}/worksheet", "worksheet", lang_code))
            for slug in get_reference_slugs(lang_code):
                pages.append(
                    (f"/{lang_code}/numbers/{slug}", "number_reference", lang_code)
                )
    for lc in get_languages_with_conjugation():
        pages.append((f"/{lc}/conjugation-cheat-sheet", "conjugation_cheat_sheet", lc))
    for lc in get_languages_with_audio_mode():
        # The listening overview is a real landing page; the drill it starts
        # (a parameterised URL, noindex) is not.
        pages.append((f"/{lc}/listening", "listen_modes", lc))
    for lc in get_languages_with_learn_materials():
        pages.append((f"/{lc}/learn", "learn", lc))
    for lc in get_languages_with_conjugation_materials():
        pages.append((f"/{lc}/learn/conjugations", "learn_conjugations", lc))
    pages.append(("/about", "about", None))
    pages.append(("/privacy", "privacy", None))
    pages.append(("/imprint", "imprint", None))
    return pages


@app.route("/sitemap.xml")
def sitemap_xml():
    """Serve sitemap.xml: every language version, each listing all the others.

    The same language annotations as each page's <head>. They are what lets a
    search engine find the ?hl= addresses and treat them as one page's versions.
    """
    lastmod = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    xml_lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    xml_lines.append(
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:xhtml="http://www.w3.org/1999/xhtml">'
    )
    for path, endpoint, lang_code in _sitemap_pages():
        versions = _page_versions(endpoint, lang_code)
        alternates = []
        if len(versions) > 1:
            alternates = [
                f'    <xhtml:link rel="alternate" hreflang="{code}" '
                f'href="{_localized_url(path, code)}"/>'
                for code in versions
            ]
            alternates.append(
                '    <xhtml:link rel="alternate" hreflang="x-default" '
                f'href="{_localized_url(path, None)}"/>'
            )
        for ui_lang in versions:
            xml_lines.append("  <url>")
            xml_lines.append(f"    <loc>{_localized_url(path, ui_lang)}</loc>")
            xml_lines.append(f"    <lastmod>{lastmod}</lastmod>")
            xml_lines.extend(alternates)
            xml_lines.append("  </url>")
    xml_lines.append("</urlset>")
    return Response("\n".join(xml_lines), mimetype="application/xml")


if __name__ == "__main__":
    app.run(debug=True)
