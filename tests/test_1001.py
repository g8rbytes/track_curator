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
    def __init__(self, text, status=200, ctype="text/html; charset=utf-8", url=URL):
        self.text, self.status_code, self.headers, self.url = text, status, {"content-type": ctype}, url

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"{self.status_code} Client Error: Refused for url: {self.url}", response=self)


def http_answering(tmp_path: Path, *bodies) -> Http:
    """Answers each request with the next body; an int answers with that status instead."""
    h = Http(cache_dir=tmp_path, min_interval=0)
    answers = list(bodies)
    h.requests = []

    def request(method, url, **kw):
        h.requests.append(url)
        a = answers.pop(0)
        return Resp("<html>Unauthorized</html>", status=a, url=url) if isinstance(a, int) else Resp(a, url=url)

    h.s.request = request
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

    def html(self, url, wait_selector=None, human_timeout_s=180):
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
    monkeypatch.setattr(tl, "_web_search", lambda q, offline=False: [(right, "Futurebound - Viper Radio 017 2022-03-18")])
    assert tl.search("Futurebound Presents Viper Radio Episode 017", 17) == right


def test_a_browser_that_cant_get_through_is_given_up_after_two_pages(tmp_path: Path):
    class StuckBrowser(FakeBrowser):
        def html(self, url, wait_selector=None, human_timeout_s=180):
            self.urls.append(url)
            raise TimeoutError("waited 180s for div.tlpItem")

    browser = StuckBrowser()
    tl = Tracklists1001(http_answering(tmp_path, WAIT, WAIT, WAIT), browser_factory=lambda: browser)
    for _ in range(3):
        with pytest.raises(Blocked):
            tl.tracklist(URL)
    assert len(browser.urls) == 2  # the third page doesn't wait on the browser again


def test_refused_requests_go_to_the_browser_and_are_not_sent_again(tmp_path: Path):
    other = URL.replace("rm4wkmk", "other").replace("008", "009")
    cached = URL.replace("rm4wkmk", "cached").replace("008", "010")
    browser = FakeBrowser()
    h = http_answering(tmp_path, 401)
    h.remember(cached, PAGE)  # fetched by an earlier run
    tl = Tracklists1001(h, browser_factory=lambda: browser)
    assert len(tl.tracklist(URL)) == 2  # 401 Unauthorized: the browser fetched it
    assert len(tl.tracklist(other)) == 2  # straight to the browser, no plain request first
    assert len(tl.tracklist(cached)) == 2  # the cache still answers without the browser
    assert h.requests == [URL] and browser.urls == [URL, other]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_without_a_browser_a_refusal_is_reported_as_blocked(tmp_path: Path, status, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)  # 429 is retried with backoff first
    tl = Tracklists1001(http_answering(tmp_path, status, status, status))
    with pytest.raises(Blocked, match=str(status)):
        tl.tracklist(URL)


def test_the_show_name_must_be_on_the_page():
    from track_curator.tracklists1001 import has_name

    base = f"{BASE}/tracklist"
    cands = [(f"{base}/r/rymszak-rymszak-radio-episode-013-2026-03-31.html", "Rymszak - Rymszak Radio Episode 013"),
             (f"{base}/a/rawkng-afterpresent-radio-episode-017-2019-08-07.html", "Rawkng - AfterPresent Radio Episode 017")]
    q = "Futurebound Presents Viper Radio Episode {:03d}"
    assert pick_tracklist(cands, q.format(13), 13, show="Viper Radio") is None
    assert pick_tracklist(cands, q.format(17), 17, show="Viper Radio") is None
    right = (f"{base}/v/futurebound-viper-radio-013-2022-01-21.html", "Futurebound - Viper Radio 013")
    assert pick_tracklist(cands + [right], q.format(13), 13, show="Viper Radio") == right[0]
    # a show name the set's own title doesn't carry (a playlist called "Best Of") isn't required
    assert pick_tracklist([right], q.format(13), 13, show="Best Of") == right[0]
    assert has_name("lumberjvck-deep-cuts-007-2025", "LUMBERJVCK's Deep Cuts")
    assert not has_name("rymszak radio episode 013", "Viper Radio")


def test_search_asks_again_for_show_and_number(tmp_path: Path):
    other_show = "<a href='/tracklist/r/rymszak-rymszak-radio-episode-013-2026-03-31.html'>Rymszak Radio Episode 013</a>"
    right = "<a href='/tracklist/v/futurebound-viper-radio-013-2022-01-21.html'>Futurebound - Viper Radio 013</a>"
    h = http_answering(tmp_path, other_show, right)
    tl = Tracklists1001(h)
    got = tl.search("Futurebound Presents Viper Radio Episode 013", 13, show="Viper Radio")
    assert got == f"{BASE}/tracklist/v/futurebound-viper-radio-013-2022-01-21.html"
    assert len(h.requests) == 2  # the title, then "Viper Radio 013"


def test_offline_reads_only_what_an_earlier_run_fetched(tmp_path: Path):
    from track_curator.tracklists1001 import NotCached

    h = http_answering(tmp_path)  # any request would fail: there are no answers
    tl = Tracklists1001(h, browser_factory=lambda: pytest.fail("no browser offline"))
    assert tl.search("Futurebound Presents Viper Radio Episode 008", 8, show="Viper Radio", offline=True) is None
    with pytest.raises(NotCached):
        tl.tracklist(URL, offline=True)
    h.remember(URL, PAGE)
    assert len(tl.tracklist(URL, offline=True)) == 2 and h.requests == []

