"""Browser.get, which Beatport searches use once Beatport turns plain requests away: it loads
the first page, then fetches the next ones from the open tab, and loads a page again when that
fetch is turned away. Runs a real (headless) Chromium; skipped when there is none."""
import http.server
import threading

import pytest

pytest.importorskip("playwright.sync_api")
from track_curator.browser import Browser  # noqa: E402

PAGE = '<html><body><script id="__NEXT_DATA__" type="application/json">{"q": "%s"}</script></body></html>'


@pytest.fixture(scope="module")
def site():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            mode = self.headers.get("Sec-Fetch-Mode", "")
            seen.append((self.path, mode))
            if "refuse-fetch" in self.path and mode != "navigate":
                self.send_response(403)  # a bot check that only lets real page loads through
                body = b"<html>Forbidden</html>"
            else:
                self.send_response(200)
                body = (PAGE % self.path).encode()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", seen
    srv.shutdown()


@pytest.fixture(scope="module")
def window(tmp_path_factory):
    try:
        b = Browser(profile_dir=tmp_path_factory.mktemp("profile"), headless=True)
    except Exception as e:  # no Chrome and no Playwright Chromium
        pytest.skip(f"no browser: {e}")
    yield b
    b.close()
    b.close()  # closing twice is fine


def test_get_loads_then_fetches_from_the_tab(site, window):
    base, seen = site
    seen.clear()
    a = window.get(f"{base}/search/tracks?q=one", marker="__NEXT_DATA__", ready="script#__NEXT_DATA__")
    b = window.get(f"{base}/search/tracks?q=two", marker="__NEXT_DATA__", ready="script#__NEXT_DATA__")
    assert "q=one" in a and "q=two" in b and "__NEXT_DATA__" in b
    assert [m for p, m in seen if p.startswith("/search/")] == ["navigate", "cors"]  # loaded, then fetched
    assert window.page.url.endswith("q=one")  # the second page never left the tab


def test_a_refused_fetch_loads_the_page_instead(site, window):
    base, seen = site
    window.get(f"{base}/search/tracks?q=first", marker="__NEXT_DATA__", ready="script#__NEXT_DATA__")
    seen.clear()
    html = window.get(f"{base}/search/tracks?q=refuse-fetch", marker="__NEXT_DATA__", ready="script#__NEXT_DATA__")
    assert "refuse-fetch" in html and "__NEXT_DATA__" in html
    assert [m for p, m in seen if p.startswith("/search/")] == ["cors", "navigate"]
