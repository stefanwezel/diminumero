"""Browser end-to-end harness.

The app runs in a thread of the test process, so a test can look in the
database it shares with the server (the temp SQLite file the root conftest
points it at, recreated around every test). Pages are driven by Playwright's
Chromium. Three rules every e2e test gets for free:

- Nothing leaves the machine: the browser resolves no host but this one (so
  GoatCounter's count.js and a redirect to Auth0 both fail), and neither does
  the server, so a run is hermetic and sends nothing anywhere.
- An uncaught JavaScript error on any page fails the test, since that is the
  kind of breakage no test-client test can see.
- A login is a signed session cookie, not Auth0: ``person.login()``.

The tests skip when Playwright's browser isn't installed, as the PDF tests
do without WeasyPrint's libraries, and aren't collected at all without the
Playwright package; CI sets ``E2E_REQUIRED=1`` so either fails there instead
of passing silently. Install it with
``uv run playwright install --only-shell chromium``. ``E2E_HEADED=1`` shows
the browser while a test runs, and ``E2E_SLOWMO=<ms>`` slows it down.
"""

import logging
import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from werkzeug.serving import make_server

from app import app as flask_app

# Every e2e module imports Playwright at the top, so without the package they
# would be collection errors that stop the whole run. Leave them out instead
# (pytest refuses a skip raised from a conftest), unless CI requires them.
try:
    import playwright.sync_api  # noqa: F401
except ImportError:
    if os.environ.get("E2E_REQUIRED"):
        raise
    collect_ignore_glob = ["test_*.py"]

# Generous for a busy CI runner, short enough that a missing element fails
# quickly rather than after Playwright's 30s default.
TIMEOUT_MS = 10_000

E2E_USER = {
    "sub": "auth0|e2e-user",
    "name": "Ada Lovelace",
    "given_name": "Ada",
    "email": "ada@example.com",
}
OTHER_USER = {
    "sub": "auth0|e2e-friend",
    "name": "Grace Hopper",
    "given_name": "Grace",
    "email": "grace@example.com",
}


def pytest_collection_modifyitems(items):
    here = Path(__file__).parent
    for item in items:
        if here in item.path.parents:
            item.add_marker(pytest.mark.e2e)


@pytest.fixture(scope="session")
def server_url():
    """The app served over real HTTP, for the whole session."""
    flask_app.config["TESTING"] = True
    # One access-log line per static file would bury a failure's own output.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    server = make_server("127.0.0.1", 0, flask_app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _no_outside_hosts(monkeypatch):
    """The server may not look up another host either (Auth0's metadata)."""
    real = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise socket.gaierror(f"e2e tests reach no other host: {host}")
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_only)


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        launched = pw.chromium.launch(
            headless=not os.environ.get("E2E_HEADED"),
            slow_mo=int(os.environ.get("E2E_SLOWMO", "0")),
            args=[
                # A clip must play without a click first: that's what Listening
                # mode's autoplay is about, and a test can't make a gesture count.
                "--autoplay-policy=no-user-gesture-required",
                # No other host resolves. Routing (below) can't see where a
                # redirect leads, and /login redirects to Auth0.
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            ],
        )
    except Exception as exc:  # the browser binary isn't downloaded
        pw.stop()
        if os.environ.get("E2E_REQUIRED"):
            raise
        first_line = str(exc).strip().splitlines()[0]
        pytest.skip(
            f"no Playwright browser ({first_line}); "
            "run `uv run playwright install --only-shell chromium`"
        )
    yield launched
    launched.close()
    pw.stop()


class Browsing:
    """A browser profile: its own cookies and localStorage, like one person."""

    def __init__(self, browser, server_url, **options):
        self.server_url = server_url
        self.context = browser.new_context(
            base_url=server_url, locale="en-GB", **options
        )
        self.context.set_default_timeout(TIMEOUT_MS)
        self.page_errors = []
        host = urlsplit(server_url).netloc

        def only_this_server(route):
            if urlsplit(route.request.url).netloc == host:
                route.continue_()
            else:
                route.abort()

        self.context.route("**/*", only_this_server)
        self.context.on("page", self._watch)
        self.page = self.context.new_page()

    def _watch(self, page):
        page.on("pageerror", lambda exc: self.page_errors.append(f"{page.url}: {exc}"))

    def new_page(self):
        return self.context.new_page()

    def login(self, user=E2E_USER):
        """Log this profile in, the way /callback would, minus Auth0."""
        serializer = flask_app.session_interface.get_signing_serializer(flask_app)
        cookie = serializer.dumps(
            {"user": {**user, "iat": int(time.time())}, "_permanent": True}
        )
        self.context.add_cookies(
            [
                {
                    "name": flask_app.config["SESSION_COOKIE_NAME"],
                    "value": cookie,
                    "url": self.server_url,
                }
            ]
        )

    def close(self):
        self.context.close()


@pytest.fixture
def people(browser, server_url):
    """A factory of independent browser profiles; closed after the test.

    Keyword arguments go to the profile's browser context: a phone is
    `people(is_mobile=True, has_touch=True, viewport=...)`.
    """
    made = []

    def make(**options):
        person = Browsing(browser, server_url, **options)
        made.append(person)
        return person

    yield make
    errors = [e for p in made for e in p.page_errors]
    for person in made:
        person.close()
    assert not errors, "JavaScript errors:\n" + "\n".join(errors)


@pytest.fixture
def me(people):
    return people()


@pytest.fixture
def page(me):
    return me.page
