# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""
Review the Listening clips in the browser, one keypress per clip.

    uv run tools/review_audio.py                 # opens http://127.0.0.1:8765
    uv run tools/review_audio.py --port 9000 --no-browser

Each clip plays with its number and its word; J (or Enter, or the right arrow)
marks it fine and moves on, F flags it. Auto mode (A) plays the list back to
back and takes a clip that ends without a key as fine, so only the bad ones
need a key (P flags the clip before, for a late reaction). "Suspicious first"
orders by bytes per character of the word, which brings forward clips with
trailing silence or extra speech, the faults a re-recording fixes.

Verdicts are saved as you go to build/audio_review.json (gitignored), keyed by
the clip's modification time: re-record a flagged clip and it comes back
unreviewed, marked as re-recorded. The page lists each language's flagged
numbers with the command that re-records them:

    uv run tools/generate_audio.py --lang fr --force --only 355 1658

By default it lists the clips recorded beyond the drill deck
(languages/<code>/numbers_listening.json); the page can switch to every clip.
Local use only: it binds to 127.0.0.1 and serves nothing but the clips under
static/audio/ and the page itself. No dependencies.
"""

import argparse
import json
import os
import re
import statistics
import sys
import tempfile
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
AUDIO_DIR = ROOT / "static" / "audio"
DEFAULT_STATE = ROOT / "build" / "audio_review.json"
VERDICTS = ("ok", "flag")
_AUDIO_PATH = re.compile(r"^/audio/([a-z]{2,3})/(\d{1,9})\.mp3$")


def _languages_package():
    """The app's languages package, imported from the repository root."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import languages
    import languages.listening

    return languages


class Review:
    """The clips there are to review, and the verdicts given so far."""

    def __init__(self, state_path, audio_dir=AUDIO_DIR):
        self.state_path = Path(state_path)
        self.audio_dir = Path(audio_dir)
        self.lock = threading.Lock()
        self.verdicts = self._load()
        self._words = {}

    def _load(self):
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def _save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self.verdicts, handle, indent=1, sort_keys=True)
        os.replace(tmp, self.state_path)

    def words(self, lang):
        """({number: word} Listening may play, set of deck numbers), cached."""
        if lang not in self._words:
            package = _languages_package()
            self._words[lang] = (
                package.listening.get_listening_numbers(lang),
                set(package.get_language_numbers(lang)),
            )
        return self._words[lang]

    def has_language(self, lang):
        """Whether `lang` is a language with a clip directory. Cheap: no listing."""
        registry = _languages_package().AVAILABLE_LANGUAGES
        return lang in registry and (self.audio_dir / lang).is_dir()

    def languages(self):
        """[{code, name, flag, new, all}] for every language with clips."""
        registry = _languages_package().AVAILABLE_LANGUAGES
        found = []
        for path in sorted(self.audio_dir.iterdir()):
            code = path.name
            if not self.has_language(code):
                continue
            try:
                words, deck = self.words(code)
            except ValueError:  # registered, but its deck doesn't load
                continue
            on_disk = {int(p.stem) for p in path.glob("*.mp3") if p.stem.isdigit()}
            playable = on_disk & set(words)
            found.append(
                {
                    "code": code,
                    "name": registry[code]["name"],
                    "flag": registry[code].get("flag", ""),
                    "new": len(playable - deck),
                    "all": len(playable),
                }
            )
        return found

    def clip_path(self, lang, number):
        return self.audio_dir / lang / f"{number}.mp3"

    def clips(self, lang, everything=False):
        """Every clip of the set, in number order, with what is known about it."""
        words, deck = self.words(lang)
        given = self.verdicts.get(lang, {})
        rows = []
        for number in sorted(words):
            if not everything and number in deck:
                continue
            path = self.clip_path(lang, number)
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            word = words[number]
            # A string: nanoseconds since 1970 are past what a JavaScript
            # number holds exactly, and a rounded stamp would never match.
            stamp = str(stat.st_mtime_ns)
            entry = given.get(str(number)) or {}
            current = entry.get("stamp") == stamp
            rows.append(
                {
                    "n": number,
                    "word": word,
                    "deck": number in deck,
                    "stamp": stamp,
                    "density": stat.st_size / (len(word) + 1),
                    "verdict": entry.get("verdict") if current else None,
                    "rerecorded": bool(entry) and not current,
                }
            )
        if rows:
            median = statistics.median(row["density"] for row in rows)
            for row in rows:
                row["ratio"] = round(row.pop("density") / median, 2)
        return rows

    def set_verdict(self, lang, number, verdict, stamp):
        """Record (or with None clear) a verdict on the clip as it is now.

        Refused (False) when the clip has changed since the page loaded it:
        the verdict was given on a recording that is no longer there.
        """
        if verdict is not None and verdict not in VERDICTS:
            return False
        words, _ = self.words(lang)
        if number not in words:
            return False
        try:
            if str(self.clip_path(lang, number).stat().st_mtime_ns) != str(stamp):
                return False
        except FileNotFoundError:
            return False
        with self.lock:
            given = self.verdicts.setdefault(lang, {})
            if verdict is None:
                given.pop(str(number), None)
            else:
                given[str(number)] = {"verdict": verdict, "stamp": str(stamp)}
            self._save()
        return True


def make_handler(review):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, status, body=b"", content_type="text/plain; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload, status=HTTPStatus.OK):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(status, body, "application/json; charset=utf-8")

        def _known_language(self, lang):
            return review.has_language(lang)

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path == "/":
                self._send(
                    HTTPStatus.OK, PAGE.encode("utf-8"), "text/html; charset=utf-8"
                )
            elif url.path == "/api/languages":
                self._json(review.languages())
            elif url.path == "/api/clips":
                lang = (query.get("lang") or [""])[0]
                if not self._known_language(lang):
                    self._send(HTTPStatus.NOT_FOUND, b"unknown language")
                    return
                everything = (query.get("set") or ["new"])[0] == "all"
                self._json(review.clips(lang, everything))
            elif match := _AUDIO_PATH.match(url.path):
                lang, number = match.group(1), int(match.group(2))
                path = review.clip_path(lang, number)
                if not self._known_language(lang) or not path.is_file():
                    self._send(HTTPStatus.NOT_FOUND, b"no such clip")
                    return
                self._send(HTTPStatus.OK, path.read_bytes(), "audio/mpeg")
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found")

        def do_POST(self):
            if urlsplit(self.path).path != "/api/verdict":
                self._send(HTTPStatus.NOT_FOUND, b"not found")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(min(length, 10_000)))
                lang, number = str(data["lang"]), int(data["n"])
                verdict, stamp = data.get("verdict"), str(data["stamp"])
            except (ValueError, KeyError, TypeError):
                self._send(HTTPStatus.BAD_REQUEST, b"bad verdict")
                return
            if not self._known_language(lang):
                self._send(HTTPStatus.NOT_FOUND, b"unknown language")
                return
            if not review.set_verdict(lang, number, verdict, stamp):
                self._send(HTTPStatus.CONFLICT, b"clip changed or unknown; reload")
                return
            self._send(HTTPStatus.NO_CONTENT)

    return Handler


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clip review</title>
<style>
  :root {
    --bg: #f6f5f2; --panel: #ffffff; --text: #1d1d1f; --muted: #6b6b70;
    --line: #e2e0db; --ok: #1f7a3d; --ok-bg: #e3f3e8; --flag: #b3261e;
    --flag-bg: #fbe4e2; --accent: #3b5bdb; --warn: #9a6700; --warn-bg: #fff4d6;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #16161a; --panel: #1f1f24; --text: #ececf1; --muted: #9a9aa5;
      --line: #33333b; --ok: #6fd38f; --ok-bg: #173323; --flag: #ff8a80;
      --flag-bg: #3a1b1a; --accent: #8ea2ff; --warn: #f5c451; --warn-bg: #3a3017;
    }
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; background: var(--bg); color: var(--text);
    font: 15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
  main { max-width: 860px; margin: 0 auto; padding: 16px; }
  .bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 12px; }
  .tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
  .tab { border: 1px solid var(--line); background: var(--panel); color: var(--text);
    border-radius: 999px; padding: 4px 12px; cursor: pointer; font: inherit; }
  .tab[aria-pressed="true"] { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent) inset; }
  .tab small { color: var(--muted); margin-left: 4px; }
  select, button { font: inherit; }
  select { background: var(--panel); color: var(--text); border: 1px solid var(--line);
    border-radius: 6px; padding: 3px 6px; }
  label { color: var(--muted); font-size: 13px; display: inline-flex; gap: 4px; align-items: center; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 12px;
    padding: 24px; text-align: center; }
  .number { font-size: 56px; font-weight: 700; letter-spacing: 0.01em;
    font-variant-numeric: tabular-nums; line-height: 1.1; }
  .word { font-size: 24px; margin-top: 6px; overflow-wrap: anywhere; }
  .meta { color: var(--muted); font-size: 13px; margin-top: 12px; min-height: 1.4em; }
  .badges { margin-top: 10px; min-height: 26px; display: flex; gap: 6px; justify-content: center; flex-wrap: wrap; }
  .badge { border-radius: 999px; padding: 2px 10px; font-size: 13px; font-weight: 600; }
  .badge.ok { color: var(--ok); background: var(--ok-bg); }
  .badge.flag { color: var(--flag); background: var(--flag-bg); }
  .badge.warn { color: var(--warn); background: var(--warn-bg); }
  .badge.none { color: var(--muted); border: 1px solid var(--line); }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; justify-content: center; margin-top: 18px; }
  .actions button { border: 1px solid var(--line); background: var(--panel); color: var(--text);
    border-radius: 8px; padding: 8px 14px; cursor: pointer; }
  .actions button.ok { border-color: var(--ok); color: var(--ok); }
  .actions button.flag { border-color: var(--flag); color: var(--flag); }
  kbd { font: 12px ui-monospace, monospace; border: 1px solid var(--line); border-bottom-width: 2px;
    border-radius: 4px; padding: 0 4px; color: var(--muted); }
  .progress { height: 6px; background: var(--line); border-radius: 999px; overflow: hidden; margin: 14px 0 4px; }
  .progress > div { height: 100%; background: var(--accent); width: 0; transition: width .2s; }
  .counts { color: var(--muted); font-size: 13px; display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .last { color: var(--muted); font-size: 13px; margin-top: 8px; min-height: 1.4em; }
  section { margin-top: 20px; }
  h2 { font-size: 15px; margin: 0 0 8px; }
  .flagged { display: flex; flex-wrap: wrap; gap: 6px; }
  .flagged button { border: 1px solid var(--flag); color: var(--flag); background: var(--flag-bg);
    border-radius: 6px; padding: 1px 8px; cursor: pointer; font: 13px ui-monospace, monospace; }
  .cmd { display: flex; gap: 8px; margin-top: 8px; align-items: flex-start; }
  .cmd code { flex: 1; background: var(--panel); border: 1px solid var(--line); border-radius: 6px;
    padding: 6px 8px; font: 12.5px ui-monospace, monospace; overflow-wrap: anywhere; }
  .cmd button { border: 1px solid var(--line); background: var(--panel); color: var(--text);
    border-radius: 6px; padding: 5px 10px; cursor: pointer; }
  .keys { color: var(--muted); font-size: 13px; line-height: 2; }
  .toast { position: fixed; left: 50%; bottom: 16px; transform: translateX(-50%);
    background: var(--flag-bg); color: var(--flag); border-radius: 8px; padding: 8px 14px;
    display: none; max-width: calc(100% - 32px); }
  .empty { color: var(--muted); padding: 32px 0; }
  @media (max-width: 520px) { .number { font-size: 40px; } .word { font-size: 19px; } }
</style>
</head>
<body>
<main>
  <div class="tabs" id="tabs"></div>
  <div class="bar">
    <label>Clips <select id="set">
      <option value="new">recorded beyond the deck</option>
      <option value="all">all clips</option>
    </select></label>
    <label>Show <select id="filter">
      <option value="todo">unreviewed</option>
      <option value="flag">flagged</option>
      <option value="all">everything</option>
    </select></label>
    <label>Order <select id="order">
      <option value="number">by number</option>
      <option value="ratio">suspicious first</option>
    </select></label>
    <label>Speed <select id="speed">
      <option value="1">1×</option><option value="1.25">1.25×</option>
      <option value="1.5">1.5×</option><option value="2">2×</option>
    </select></label>
    <label><input type="checkbox" id="auto"> Auto</label>
  </div>

  <div class="card" id="card">
    <div class="number" id="number">–</div>
    <div class="word" id="word"></div>
    <div class="badges" id="badges"></div>
    <div class="meta" id="meta">Press <kbd>Space</kbd> to start.</div>
    <div class="actions">
      <button id="back" title="Previous (K, ←)">◀ Back</button>
      <button id="play" title="Replay (Space)">▶ Play</button>
      <button id="ok" class="ok" title="Fine, next (J, →, Enter)">✓ Fine</button>
      <button id="flag" class="flag" title="Flag, next (F)">⚑ Flag</button>
      <button id="clear" title="Clear verdict (U)">Clear</button>
    </div>
    <div class="progress"><div id="bar"></div></div>
    <div class="counts"><span id="position"></span><span id="tally"></span></div>
    <div class="last" id="last"></div>
  </div>

  <section>
    <h2>Flagged in <span id="flag-lang"></span></h2>
    <div class="flagged" id="flagged"></div>
    <div class="cmd" id="cmd-row" hidden>
      <code id="cmd"></code><button id="copy">Copy</button>
    </div>
    <p class="keys" id="no-flags">Nothing flagged yet.</p>
  </section>

  <section class="keys">
    <kbd>Space</kbd> replay · <kbd>J</kbd>/<kbd>→</kbd>/<kbd>Enter</kbd> fine, next ·
    <kbd>F</kbd> flag, next · <kbd>P</kbd> flag the previous clip ·
    <kbd>K</kbd>/<kbd>←</kbd> back · <kbd>U</kbd> clear · <kbd>A</kbd> auto ·
    <kbd>S</kbd> speed. Auto plays clip after clip and takes one that ends with
    no key pressed as fine.
  </section>
</main>
<div class="toast" id="toast"></div>
<audio id="audio" preload="auto"></audio>

<script>
(() => {
  const $ = (id) => document.getElementById(id);
  const audio = $("audio");
  const store = {
    get(key, fallback) {
      try { return localStorage.getItem("clip-review:" + key) ?? fallback; } catch { return fallback; }
    },
    set(key, value) {
      try { localStorage.setItem("clip-review:" + key, value); } catch {}
    },
  };

  let languages = [];
  let lang = store.get("lang", "");
  let clips = [];        // every clip of the language and set, by number
  let queue = [];        // the clips shown, in order
  let index = 0;
  let started = false;   // a key or click has happened: autoplay is allowed
  let autoTimer = null;
  let previous = null;   // the clip shown before this one, for P
  const blobs = new Map();

  for (const id of ["set", "filter", "order", "speed"]) {
    $(id).value = store.get(id, $(id).value);
  }
  $("auto").checked = store.get("auto", "0") === "1";
  audio.playbackRate = Number($("speed").value);

  function toast(text) {
    const el = $("toast");
    el.textContent = text;
    el.style.display = "block";
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => (el.style.display = "none"), 3500);
  }

  async function getJSON(url) {
    const response = await fetch(url);
    if (!response.ok) throw new Error(await response.text());
    return response.json();
  }

  function clipURL(clip) {
    return `/audio/${clip.lang}/${clip.n}.mp3?v=${clip.stamp}`;
  }

  // Fetched as blobs, so every clip is seekable and the next few are ready.
  // Only the most recent few dozen are kept.
  function fetchBlob(clip) {
    const key = clipURL(clip);
    if (!blobs.has(key)) {
      const pending = fetch(key).then((r) => {
        if (!r.ok) throw new Error("clip missing");
        return r.blob();
      }).then((b) => URL.createObjectURL(b));
      pending.catch(() => blobs.delete(key));
      blobs.set(key, pending);
      for (const [old, url] of blobs) {
        if (blobs.size <= 48) break;
        if (old === key) continue;
        blobs.delete(old);
        url.then((u) => { if (audio.src !== u) URL.revokeObjectURL(u); }, () => {});
      }
    }
    return blobs.get(key);
  }

  function prefetch() {
    for (let i = index + 1; i <= index + 4 && i < queue.length; i++) {
      fetchBlob(queue[i]).catch(() => {});
    }
  }

  function renderTabs() {
    const set = $("set").value;
    $("tabs").replaceChildren(...languages.filter((l) => l[set] > 0).map((l) => {
      const button = document.createElement("button");
      button.className = "tab";
      button.setAttribute("aria-pressed", String(l.code === lang));
      button.textContent = `${l.flag} ${l.name}`;
      const count = document.createElement("small");
      count.textContent = l[set].toLocaleString("en-US");
      button.append(count);
      button.addEventListener("click", () => { button.blur(); switchLanguage(l.code); });
      return button;
    }));
  }

  function buildQueue(keepNumber) {
    const filter = $("filter").value;
    queue = clips.filter((c) =>
      filter === "all" ? true : filter === "flag" ? c.verdict === "flag" : !c.verdict);
    if ($("order").value === "ratio") {
      queue.sort((a, b) => b.ratio - a.ratio || a.n - b.n);
    }
    const at = keepNumber == null ? -1 : queue.findIndex((c) => c.n === keepNumber);
    index = at >= 0 ? at : 0;
  }

  // Only the latest request is shown: switching language while another list
  // is still loading must not land the slower one under the wrong tab.
  let loading = 0;
  async function loadClips(keepNumber) {
    const ticket = ++loading;
    const code = lang;
    const loaded = await getJSON(`/api/clips?lang=${code}&set=${$("set").value}`);
    if (ticket !== loading) return;
    for (const clip of loaded) clip.lang = code;
    clips = loaded;
    buildQueue(keepNumber);
    previous = null;
    show();
  }

  async function switchLanguage(code) {
    lang = code;
    store.set("lang", code);
    renderTabs();
    // Nothing to act on until this language's list is in.
    clips = [];
    queue = [];
    index = 0;
    audio.pause();
    $("number").textContent = "…";
    $("word").textContent = "";
    $("badges").replaceChildren();
    $("meta").textContent = "Loading…";
    await loadClips();
  }

  function current() {
    return queue[index];
  }

  function show() {
    clearTimeout(autoTimer);
    const clip = current();
    renderSide();
    if (!clip) {
      audio.removeAttribute("src");
      $("number").textContent = "✓";
      $("word").textContent = "";
      $("badges").replaceChildren();
      $("meta").innerHTML = '<span class="empty">Nothing left in this list.</span>';
      $("position").textContent = "";
      $("bar").style.width = "100%";
      return;
    }
    $("number").textContent = clip.n.toLocaleString("en-US");
    $("word").textContent = clip.word;
    $("word").lang = clip.lang;
    const badges = [];
    const badge = (cls, text) => {
      const el = document.createElement("span");
      el.className = "badge " + cls;
      el.textContent = text;
      badges.push(el);
    };
    if (clip.verdict === "ok") badge("ok", "✓ fine");
    else if (clip.verdict === "flag") badge("flag", "⚑ flagged");
    else badge("none", "unreviewed");
    if (clip.rerecorded) badge("warn", "re-recorded since its verdict");
    if (clip.ratio >= 1.8) badge("warn", `${clip.ratio}× bytes per letter`);
    $("badges").replaceChildren(...badges);
    $("meta").textContent = `${lang} · ${clip.deck ? "deck" : "beyond the deck"} · size ratio ${clip.ratio}`;
    $("position").textContent = `${index + 1} of ${queue.length}`;
    $("bar").style.width = `${(index / Math.max(queue.length, 1)) * 100}%`;
    if (started) play();
    prefetch();
  }

  async function play() {
    const clip = current();
    if (!clip) return;
    clearTimeout(autoTimer);
    try {
      const url = await fetchBlob(clip);
      if (current() !== clip) return;
      if (audio.src !== url) audio.src = url;
      audio.currentTime = 0;
      audio.playbackRate = Number($("speed").value);
      await audio.play();
    } catch (error) {
      if (error.name !== "AbortError") toast(`Couldn't play ${clip.n}: ${error.message}`);
    }
  }

  audio.addEventListener("loadedmetadata", () => {
    const clip = current();
    if (clip) {
      $("meta").textContent = `${lang} · ${clip.deck ? "deck" : "beyond the deck"} · ` +
        `${audio.duration.toFixed(2)} s · size ratio ${clip.ratio}`;
    }
  });

  audio.addEventListener("ended", () => {
    if (!$("auto").checked) return;
    const clip = current();
    autoTimer = setTimeout(() => {
      if (current() === clip) judge(clip.verdict || "ok");
    }, 450);
  });

  async function save(clip, verdict) {
    const response = await fetch("/api/verdict", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ lang: clip.lang, n: clip.n, verdict, stamp: clip.stamp }),
    });
    if (!response.ok) {
      toast(`Not saved for ${clip.n}: ${await response.text()}`);
      return false;
    }
    clip.verdict = verdict;
    clip.rerecorded = false;
    return true;
  }

  async function judge(verdict) {
    const clip = current();
    if (!clip) return;
    clearTimeout(autoTimer);
    if (!(await save(clip, verdict))) return;
    previous = clip;
    $("last").textContent = `${clip.n.toLocaleString("en-US")} ${verdict === "flag" ? "⚑ flagged" : "✓ fine"}` +
      (verdict === "ok" ? " · P to flag it" : "");
    next();
  }

  async function flagPrevious() {
    if (!previous || previous.verdict === "flag") return;
    if (await save(previous, "flag")) {
      $("last").textContent = `${previous.n.toLocaleString("en-US")} ⚑ flagged`;
      renderSide();
    }
  }

  function next() {
    if (index < queue.length) index += 1;
    show();
  }

  function back() {
    if (index > 0) index -= 1;
    show();
  }

  async function clear() {
    const clip = current();
    if (clip && (await save(clip, null))) show();
  }

  function renderSide() {
    const reviewed = clips.filter((c) => c.verdict).length;
    const flagged = clips.filter((c) => c.verdict === "flag");
    $("tally").textContent =
      `${reviewed.toLocaleString("en-US")} of ${clips.length.toLocaleString("en-US")} reviewed · ${flagged.length} flagged`;
    const entry = languages.find((l) => l.code === lang);
    $("flag-lang").textContent = entry ? entry.name : lang;
    $("flagged").replaceChildren(...flagged.map((c) => {
      const button = document.createElement("button");
      button.textContent = c.n.toLocaleString("en-US");
      button.title = c.word;
      button.addEventListener("click", () => {
        button.blur();
        $("filter").value = "flag";
        store.set("filter", "flag");
        buildQueue(c.n);
        show();
      });
      return button;
    }));
    $("no-flags").hidden = flagged.length > 0;
    $("cmd-row").hidden = flagged.length === 0;
    $("cmd").textContent =
      `uv run tools/generate_audio.py --lang ${lang} --force --only ${flagged.map((c) => c.n).join(" ")}`;
  }

  function start() {
    if (started) return false;
    started = true;
    play();
    return true;
  }

  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target.tagName === "SELECT" && e.key.startsWith("Arrow")) return;
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    const actions = {
      " ": () => start() || play(),
      j: () => judge("ok"), Enter: () => judge("ok"), ArrowRight: () => judge("ok"),
      f: () => judge("flag"),
      p: flagPrevious,
      k: back, ArrowLeft: back,
      u: clear,
      a: () => { $("auto").checked = !$("auto").checked; $("auto").dispatchEvent(new Event("change")); },
      s: () => {
        const speed = $("speed");
        speed.selectedIndex = (speed.selectedIndex + 1) % speed.options.length;
        speed.dispatchEvent(new Event("change"));
      },
    };
    const action = actions[key];
    if (!action) return;
    e.preventDefault();
    if (key !== " ") started = true;
    action();
  });

  for (const [id, handler] of [
    ["back", back], ["play", () => start() || play()], ["ok", () => judge("ok")],
    ["flag", () => judge("flag")], ["clear", clear],
  ]) {
    $(id).addEventListener("click", (e) => { e.currentTarget.blur(); started = true; handler(); });
  }

  $("set").addEventListener("change", async (e) => {
    e.target.blur();
    store.set("set", e.target.value);
    renderTabs();
    if (!languages.some((l) => l.code === lang && l[e.target.value] > 0)) {
      const first = languages.find((l) => l[e.target.value] > 0);
      if (first) return switchLanguage(first.code);
    }
    await loadClips();
  });
  for (const id of ["filter", "order"]) {
    $(id).addEventListener("change", (e) => {
      e.target.blur();
      store.set(id, e.target.value);
      buildQueue(current() && current().n);
      show();
    });
  }
  $("speed").addEventListener("change", (e) => {
    e.target.blur();
    store.set("speed", e.target.value);
    audio.playbackRate = Number(e.target.value);
  });
  $("auto").addEventListener("change", (e) => {
    e.target.blur();
    store.set("auto", e.target.checked ? "1" : "0");
    if (e.target.checked && started && audio.ended) judge(current()?.verdict || "ok");
  });
  $("copy").addEventListener("click", async (e) => {
    e.currentTarget.blur();
    try {
      await navigator.clipboard.writeText($("cmd").textContent);
      e.currentTarget.textContent = "Copied";
      setTimeout(() => ($("copy").textContent = "Copy"), 1500);
    } catch {
      toast("Couldn't copy; select the command instead.");
    }
  });

  (async () => {
    try {
      languages = await getJSON("/api/languages");
      const set = $("set").value;
      if (!languages.some((l) => l.code === lang && l[set] > 0)) {
        const first = languages.find((l) => l[set] > 0) || languages[0];
        lang = first ? first.code : "";
      }
      renderTabs();
      if (lang) await loadClips();
    } catch (error) {
      toast(`Couldn't load: ${error.message}`);
    }
  })();
})();
</script>
</body>
</html>
"""


def parse_args():
    parser = argparse.ArgumentParser(
        description="Review Listening clips in the browser.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--state",
        type=Path,
        default=DEFAULT_STATE,
        help=f"Where verdicts are kept (default: {DEFAULT_STATE.relative_to(ROOT)}).",
    )
    parser.add_argument("--no-browser", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    review = Review(args.state)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(review))
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Reviewing clips at {url}  (verdicts in {args.state}; Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
