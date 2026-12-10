"""1001Tracklists: bot checks that answer 200 OK, the browser fallback, and picking the right page."""
from pathlib import Path

import pytest

from track_curator.http import Blocked, Http
from track_curator.tracklists1001 import BASE, Tracklists1001, label_numbers, pick_tracklist

WAIT = ("<html><head><title>Please wait</title><script>/* 60 KB of challenge script */</script></head>"
        "<body>Please wait, you will be forwarded to the requested page.</body></html>")
PAGE = ("<html><body><div class='tlpItem'><span class='trackValue'>Futurebound - Bloodlines</span></div>"
        "<div class='tlpItem'><span class='trackValue'>Matrix - Pulse</span></div></body></html>")
URL = f"{BASE}/tracklist/rm4wkmk/futurebound-viper-radio-008-2021-10-25.html"


class Resp:
    def __init__(self, text, status=200, ctype="text/html; charset=utf-8"):
        self.text, self.status_code, self.headers, self.url = text, status, {"content-type": ctype}, URL

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def http_answering(tmp_path: Path, *bodies) -> Http:
    h = Http(cache_dir=tmp_path, min_interval=0)
    answers = list(bodies)
    h.s.request = lambda *a, **k: Resp(answers.pop(0))
    return h


def test_a_please_wait_page_is_blocked_and_never_cached(tmp_path: Path):
    h = http_answering(tmp_path, WAIT, PAGE)
    with pytest.raises(Blocked, match="please wait"):
        h.text(URL)
    assert not list(tmp_path.glob("*.json"))
    assert h.text(URL) == PAGE and h.text(URL) == PAGE  # fetched once, then cached


def test_a_cached_please_wait_page_is_fetched_again(tmp_path: Path):
    h = http_answering(tmp_path, PAGE)
    h._store(h._key("GET", URL, None, None), URL, WAIT)  # what 0.2.5 cached
    assert h.text(URL) == PAGE


def test_json_that_mentions_the_phrase_is_not_a_bot_check(tmp_path: Path):
    body = '{"description": "you will be forwarded to the requested page"}'
    h = Http(cache_dir=tmp_path, min_interval=0)
    h.s.request = lambda *a, **k: Resp(body, ctype="application/json")
    assert h.text("https://api-v2.soundcloud.com/tracks/1") == body


class FakeBrowser:
    def __init__(self):
        self.urls = []

    def html(self, url, wait_selector=None):
        self.urls.append(url)
        return PAGE

    def close(self):
        pass


def test_blocked_pages_open_in_the_browser_once_and_are_cached(tmp_path: Path):
    browser = FakeBrowser()
    h = http_answering(tmp_path, WAIT)
    tl = Tracklists1001(h, browser_factory=lambda: browser)
    assert [e.display for e in tl.tracklist(URL)] == ["Futurebound - Bloodlines", "Matrix - Pulse"]
    assert browser.urls == [URL]
    again = Tracklists1001(Http(cache_dir=tmp_path, min_interval=0))  # a later run, without --browser
    assert len(again.tracklist(URL)) == 2


def test_without_a_browser_a_please_wait_page_says_blocked(tmp_path: Path):
    tl = Tracklists1001(http_answering(tmp_path, WAIT))
    with pytest.raises(Blocked):
        tl.tracklist(URL)


def test_dates_are_not_episode_numbers():
    assert label_numbers("futurebound viper radio 063 2026 11 13") == {63}
    assert label_numbers("Futurebound - Viper Radio 041 @ WOMB, Tokyo, Japan 2024-08-23") == {41}
    assert label_numbers("Viper Radio 008 25.10.2021") == {8}
    base = f"{BASE}/tracklist"
    cands = [(f"{base}/a/futurebound-viper-radio-063-2026-11-13.html", "Futurebound - Viper Radio 063 2026-11-13"),
             (f"{base}/b/futurebound-viper-radio-010-2021-12-17.html", "Futurebound - Viper Radio 010 2021-12-17"),
             (f"{base}/c/futurebound-viper-radio-041-womb-tokyo-japan-2024-08-23.html", "Futurebound - Viper Radio 041"),
             (f"{base}/d/futurebound-viper-radio-008-2021-10-25.html", "Futurebound - Viper Radio 008 2021-10-25"),
             (f"{base}/e/futurebound-viper-radio-013-2022-01-21.html", "Futurebound - Viper Radio 013 2022-01-21")]
    q = "Futurebound Presents Viper Radio Episode {:03d}"
    assert pick_tracklist(cands, q.format(13), 13).endswith("/e/futurebound-viper-radio-013-2022-01-21.html")
    for n in (17, 23, 25):
        assert pick_tracklist(cands, q.format(n), n) is None  # only another episode's date matches
    assert pick_tracklist(cands, q.format(8), 8).endswith("-008-2021-10-25.html")


def test_search_falls_back_to_the_web_when_no_site_result_is_the_set(tmp_path: Path, monkeypatch):
    site = ("<a href='/tracklist/a/futurebound-viper-radio-010-2021-12-17.html'>Futurebound - Viper Radio 010</a>")
    tl = Tracklists1001(http_answering(tmp_path, site))
    right = f"{BASE}/tracklist/z/futurebound-viper-radio-017-2022-03-18.html"
    monkeypatch.setattr(tl, "_web_search", lambda q: [(right, "Futurebound - Viper Radio 017 2022-03-18")])
    assert tl.search("Futurebound Presents Viper Radio Episode 017", 17) == right


def test_a_browser_that_cant_get_through_is_given_up_after_two_pages(tmp_path: Path):
    class StuckBrowser(FakeBrowser):
        def html(self, url, wait_selector=None):
            self.urls.append(url)
            raise TimeoutError("waited 180s for div.tlpItem")

    browser = StuckBrowser()
    tl = Tracklists1001(http_answering(tmp_path, WAIT, WAIT, WAIT), browser_factory=lambda: browser)
    for _ in range(3):
        with pytest.raises(Blocked):
            tl.tracklist(URL)
    assert len(browser.urls) == 2  # the third page doesn't wait on the browser again
