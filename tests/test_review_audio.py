"""tools/review_audio.py: the local page for reviewing Listening clips.

Run against a copy of a few clips, so a test never touches static/audio.
"""

import json
import os
import shutil
import threading
import urllib.error
import urllib.request

import pytest
from languages import get_language_numbers
from languages.listening import get_listening_numbers
from tools import review_audio

CLIPS = {"es": [7, 500, 1_650], "ja": [7]}


@pytest.fixture
def review(tmp_path):
    for lang, numbers in CLIPS.items():
        (tmp_path / "audio" / lang).mkdir(parents=True)
        for n in numbers:
            shutil.copy(
                review_audio.AUDIO_DIR / lang / f"{n}.mp3",
                tmp_path / "audio" / lang / f"{n}.mp3",
            )
    return review_audio.Review(tmp_path / "state.json", tmp_path / "audio")


@pytest.fixture
def server(review):
    httpd = review_audio.ThreadingHTTPServer(
        ("127.0.0.1", 0), review_audio.make_handler(review)
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


def _get(url):
    try:
        with urllib.request.urlopen(url) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _post(url, payload):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    return _get(request)


def test_the_clips_recorded_beyond_the_deck_are_listed_by_default(review):
    assert 7 in get_language_numbers("es") and 500 not in get_language_numbers("es")
    assert [c["n"] for c in review.clips("es")] == [500, 1_650]
    assert [c["n"] for c in review.clips("es", everything=True)] == [7, 500, 1_650]
    clip = review.clips("es")[0]
    assert clip["word"] == get_listening_numbers("es")[500] == "quinientos"
    assert clip["verdict"] is None and clip["rerecorded"] is False
    languages = {entry["code"]: entry for entry in review.languages()}
    assert (languages["es"]["new"], languages["es"]["all"]) == (2, 3)
    assert (languages["ja"]["new"], languages["ja"]["all"]) == (0, 1)


def test_a_verdict_is_kept_until_the_clip_is_recorded_again(review, tmp_path):
    clip = review.clips("es")[0]
    assert review.set_verdict("es", 500, "flag", clip["stamp"])

    again = review_audio.Review(tmp_path / "state.json", tmp_path / "audio")
    assert again.clips("es")[0]["verdict"] == "flag"

    path = tmp_path / "audio" / "es" / "500.mp3"
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    rerecorded = again.clips("es")[0]
    assert rerecorded["verdict"] is None and rerecorded["rerecorded"] is True


def test_a_verdict_on_a_stale_or_unknown_clip_is_refused(review):
    clip = review.clips("es")[0]
    assert not review.set_verdict("es", 500, "ok", str(int(clip["stamp"]) - 1))
    assert not review.set_verdict("es", 500, "maybe", clip["stamp"])
    assert not review.set_verdict("es", 123_456_789, "ok", clip["stamp"])
    assert review.set_verdict("es", 500, "ok", clip["stamp"])
    assert review.set_verdict("es", 500, None, clip["stamp"])
    assert review.clips("es")[0]["verdict"] is None


def test_the_stamp_survives_a_javascript_number(review):
    """Nanosecond mtimes are past 2**53: as a JSON number the page would round it."""
    stamp = review.clips("es")[0]["stamp"]
    assert isinstance(stamp, str) and int(stamp) > 2**53


def test_the_page_and_its_api(server, review, tmp_path):
    status, body = _get(server + "/")
    assert status == 200 and b"<title>Clip review</title>" in body

    status, body = _get(server + "/api/clips?lang=es")
    clips = json.loads(body)
    assert status == 200 and [c["n"] for c in clips] == [500, 1_650]

    status, body = _get(server + "/audio/es/500.mp3")
    assert status == 200
    assert body == (tmp_path / "audio" / "es" / "500.mp3").read_bytes()

    stamp = clips[0]["stamp"]
    verdict = {"lang": "es", "n": 500, "verdict": "flag", "stamp": stamp}
    assert _post(server + "/api/verdict", verdict)[0] == 204
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved == {"es": {"500": {"verdict": "flag", "stamp": stamp}}}
    assert _post(server + "/api/verdict", {**verdict, "stamp": "1"})[0] == 409
    assert _post(server + "/api/verdict", {"lang": "es"})[0] == 400


@pytest.mark.parametrize(
    "path",
    [
        "/audio/es/999999.mp3",
        "/audio/xx/7.mp3",
        "/audio/es/../../app.py",
        "/audio/es/%2e%2e/7.mp3",
        "/api/clips?lang=../es",
        "/static/audio/es/500.mp3",
    ],
)
def test_nothing_but_the_clips_is_served(server, path):
    assert _get(server + path)[0] == 404
