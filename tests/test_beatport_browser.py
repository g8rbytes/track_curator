"""Beatport searches when Beatport turns plain requests away: the run's browser window
fetches them instead (with --browser), and what it fetched is cached."""
import json
from pathlib import Path

import pytest

from track_curator.beatport import Beatport
from track_curator.http import Blocked, Http

SEARCH = "https://www.beatport.com/search/tracks"
BOT_CHECK = "<html><head><title>Access denied</title></head><body>captcha</body></html>"


def search_page(*names) -> str:
    items = [{"track_id": i, "track_name": n, "mix_name": "Original Mix",
              "artists": [{"artist_name": "Matrix & Futurebound", "artist_type_name": "Artist"}]}
             for i, n in enumerate(names, 1)]
    data = {"props": {"pageProps": {"dehydratedState": {"queries": [
        {"queryKey": ["search-tracks", {"q": "x"}], "state": {"data": {"data": items}}}]}}}}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'


class Resp:
    def __init__(self, text, status=200, url=SEARCH):
        self.text, self.status_code, self.url = text, status, url
        self.headers = {"content-type": "text/html; charset=utf-8"}

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"{self.status_code} Client Error: Forbidden for url: {self.url}", response=self)


def http_answering(tmp_path: Path, *answers) -> Http:
    """Answers each plain request with the next answer: a page, or (status, page)."""
    h = Http(cache_dir=tmp_path, min_interval=0)
    queue = list(answers)
    h.requests = []

    def request(method, url, params=None, **kw):
        h.requests.append(params["q"] if params else url)
        a = queue.pop(0)
        return Resp(a[1], status=a[0]) if isinstance(a, tuple) else Resp(a)

    h.s.request = request
    return h


class Window:
    """The run's browser window, as Beatport sees it."""

    def __init__(self, fail=0):
        self.urls, self.fail = [], fail

    def get(self, url, marker, ready, timeout_s=60):
        self.urls.append(url)
        if self.fail:
            self.fail -= 1
            raise TimeoutError("waited 60s for script#__NEXT_DATA__")
        assert marker == "__NEXT_DATA__"
        return search_page("Magnetic Eyes")


@pytest.mark.parametrize("refusal", [(403, BOT_CHECK), (403, "<html>Forbidden</html>"), (401, "<html>no</html>")])
def test_refused_searches_go_to_the_browser_window_and_are_cached(tmp_path: Path, refusal):
    window = Window()
    h = http_answering(tmp_path, search_page("Cached One"), refusal)
    bp = Beatport(h, browser_factory=lambda: window)
    assert [t["name"] for t in bp.search("matrix cached one")] == ["Cached One"]  # plain request worked
    assert [t["name"] for t in bp.search("matrix magnetic eyes")] == ["Magnetic Eyes"]  # refused: the window
    assert [t["name"] for t in bp.search("matrix other")] == ["Magnetic Eyes"]  # straight to the window
    assert [t["name"] for t in bp.search("matrix cached one")] == ["Cached One"]  # the cache still answers
    assert h.requests == ["matrix cached one", "matrix magnetic eyes"]
    assert window.urls == [f"{SEARCH}?q=matrix+magnetic+eyes", f"{SEARCH}?q=matrix+other"]
    later = Beatport(Http(cache_dir=tmp_path, min_interval=0))  # a later run reads the window's pages from the cache
    assert [t["name"] for t in later.search("matrix other")] == ["Magnetic Eyes"]


def test_without_a_browser_a_refusal_says_to_use_one(tmp_path: Path):
    bp = Beatport(http_answering(tmp_path, (403, BOT_CHECK)))
    with pytest.raises(Blocked, match="--browser"):
        bp.search("matrix magnetic eyes")


def test_a_window_that_keeps_failing_is_given_up_after_three_pages(tmp_path: Path):
    window = Window(fail=5)
    bp = Beatport(http_answering(tmp_path, (403, BOT_CHECK)), browser_factory=lambda: window)
    for _ in range(5):
        with pytest.raises(Blocked):
            bp.search("matrix magnetic eyes")
    assert len(window.urls) == 3


def test_a_window_that_recovers_keeps_going(tmp_path: Path):
    window = Window(fail=2)
    bp = Beatport(http_answering(tmp_path, (403, BOT_CHECK)), browser_factory=lambda: window)
    for q in ("a", "b"):
        with pytest.raises(Blocked):
            bp.search(q)
    assert bp.search("c") and bp.search("d") and len(window.urls) == 4


def test_other_errors_are_not_refusals(tmp_path: Path):
    window = Window()
    bp = Beatport(http_answering(tmp_path, (404, "<html>Not found</html>")), browser_factory=lambda: window)
    with pytest.raises(Exception, match="404"):
        bp.search("matrix magnetic eyes")
    assert not window.urls


def test_a_run_opens_one_window_for_every_site_and_closes_it(tmp_path: Path, monkeypatch):
    import track_curator.browser as browser
    from track_curator.pipeline import Curator, Options

    opened = []

    class OneWindow:
        def __init__(self, *a, **k):
            self.closed = 0
            opened.append(self)

        def close(self):
            self.closed += 1

    monkeypatch.setattr(browser, "Browser", OneWindow)
    cur = Curator(Options(out_dir=tmp_path, browser=True), http=Http(cache_dir=tmp_path), log=lambda *_: None)
    assert not opened  # only once a site needs it
    assert cur.tl._browser_factory() is cur.bp._browser_factory() is cur.browser_window()
    cur.close()
    cur.close()
    assert len(opened) == 1 and opened[0].closed == 1
    assert Curator(Options(out_dir=tmp_path), http=Http(cache_dir=tmp_path)).bp._browser_factory is None


def test_a_window_that_wont_open_is_not_tried_for_every_page(tmp_path: Path, monkeypatch):
    import track_curator.browser as browser
    from track_curator.pipeline import Curator, Options

    tries = []

    def wont_open(*a, **k):
        tries.append(1)
        raise RuntimeError("the profile is in use by another Chrome")

    monkeypatch.setattr(browser, "Browser", wont_open)
    cur = Curator(Options(out_dir=tmp_path, browser=True), http=Http(cache_dir=tmp_path), log=lambda *_: None)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="in use"):
            cur.browser_window()
    assert len(tries) == 1
