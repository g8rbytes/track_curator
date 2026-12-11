"""The cart step against a stand-in for beatport.com's cart controls (tests/beatport_site),
in a real browser. Skipped when Playwright or a Chromium isn't available."""
import functools
import glob
import http.server
import json
import re
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

import track_curator.beatport as B
from track_curator.models import BeatportMatch

sync_api = pytest.importorskip("playwright.sync_api")
SITE = Path(__file__).parent / "beatport_site"
CART = "lumberjvcks_deep_cuts_18_18"


# The stand-in's cart API (variant R), like beatport.com's /v4/my/carts/: cart id -> name and
# track ids. hide: track ids GET leaves out until they are next added or taken out (stale data);
# drop: track ids whose next POST answers 201 but isn't kept (a lost save).
API: dict = {}


def api(*carts: tuple, hide=(), drop=(), owned=()) -> None:
    API.clear()
    API.update(carts={100 + i: {"name": n, "tracks": list(t)} for i, (n, t) in enumerate(carts)},
               hide=set(hide), drop=set(drop), owned=set(owned), posts=0, deletes=0)


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass

    def _json(self, code: int, body=None) -> None:
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        m = re.fullmatch(r"/v4/my/carts/(\d+)(/?)", path)
        if path == "/v4/my/carts/":
            return self._json(200, {"results": [{"id": i, "name": c["name"]} for i, c in API["carts"].items()]})
        if m and not m.group(2):
            self.send_response(301)
            self.send_header("Location", path + "/")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if m:
            time.sleep(0.05)
            c = API["carts"][int(m.group(1))]
            shown = [t for t in c["tracks"] if t not in API["hide"]]
            return self._json(200, {"id": int(m.group(1)), "name": c["name"], "default": False, "person_id": 1,
                                    "release_ids": [], "track_ids": shown,
                                    "summary": {"item_count": len(c["tracks"]), "price": {}}})
        return super().do_GET()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        m = re.fullmatch(r"/v4/my/carts/(\d+)/items/", path)
        if m:
            time.sleep(0.2)
            tid = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))["item_id"]
            c = API["carts"][int(m.group(1))]
            API["posts"] += 1
            API["hide"].discard(tid)
            if tid in c["tracks"]:
                return self._json(400, {"detail": "This item is already in your cart"})
            if tid in API["owned"]:
                return self._json(400, {})
            if tid in API["drop"]:
                API["drop"].discard(tid)
            else:
                c["tracks"].append(tid)
            return self._json(201, {"id": tid + 1000000, "item_id": tid, "cart": int(m.group(1))})
        # the slow cart saves of variant A: answer after ?ms=, with an error for ?fail=1
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        time.sleep(int(q.get("ms", ["0"])[0]) / 1000)
        self.send_response(500 if q.get("fail") else 200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_DELETE(self):
        m = re.fullmatch(r"/v4/my/carts/(\d+)/items/(\d+)/", urllib.parse.urlparse(self.path).path)
        if not m:
            return self._json(404)
        c, tid = API["carts"][int(m.group(1))], int(m.group(2)) - 1000000
        API["deletes"] += 1
        API["hide"].discard(tid)
        if tid in c["tracks"]:
            c["tracks"].remove(tid)
        self._json(204)


@pytest.fixture(scope="module")
def site():
    handler = functools.partial(Handler, directory=str(SITE))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture(scope="module")
def page(site):
    pw = sync_api.sync_playwright().start()
    browser = None
    for kw in [{}] + [{"executable_path": p} for p in glob.glob("/opt/pw-browsers/chromium-*/chrome-linux*/chrome")]:
        try:
            browser = pw.chromium.launch(**kw)
            break
        except Exception:
            continue
    if browser is None:
        pw.stop()
        pytest.skip("no Chromium for Playwright")
    pg = browser.new_page(viewport={"width": 1280, "height": 900})
    pg.set_default_timeout(10000)
    yield pg
    browser.close()
    pw.stop()


@pytest.fixture(autouse=True)
def beatport_is_the_mock(site, monkeypatch):
    monkeypatch.setattr(B, "WEB", site)
    monkeypatch.setattr(B, "CARTS_URL", f"{site}/carts.html?/account/carts")
    monkeypatch.setattr(B, "TRUST_BOXES", True)  # variant R tests turn this off, like beatport.com
    monkeypatch.setattr(B, "DATA_WAIT", 2)
    api()


class Window:
    def __init__(self, page):
        self.page = page


def setup(page, site, *custom, main=(), variant="A", **kw):
    st = {"carts": [{"key": "cart", "name": "Main Cart", "items": list(main)}, {"key": "hold-bin", "name": "Hold Bin", "items": []}]
          + [{"key": n, "name": n, "items": list(items)} for n, items in custom],
          "def": "cart", "variant": variant, "buyClicks": 0, "caretClicks": 0, **kw}
    page.goto(f"{site}/setup.html#" + urllib.parse.quote(json.dumps(st)))
    page.wait_for_selector("#out:has-text('ok')")


def state(page, site) -> dict:
    page.goto(f"{site}/state.html")
    st = json.loads(page.inner_text("#out"))
    return {c["name"]: c["items"] for c in st["carts"]} | {"buy clicks": st["buyClicks"]}


def tracks(site, *ids):
    return [BeatportMatch(track_id=i if isinstance(i, int) else 0, url=f"{site}/track.html?id={i}", artists="A", name=f"T{i}")
            for i in ids]


def fill(page, ms, name, debug=None) -> list[str]:
    logs = []
    B.fill_cart(ms, Window(page), cart_name=name, log=logs.append, ask=lambda _: None, debug_dir=debug)
    return logs


def test_creates_the_cart_and_ticks_it_without_touching_buy_or_main_cart(page, site):
    setup(page, site, main=["1", "2"])
    ms = tracks(site, 1, 2, 3)
    logs = fill(page, ms, CART)
    st = state(page, site)
    assert st[CART] == ["1", "2", "3"] and st["Main Cart"] == ["1", "2"] and st["buy clicks"] == 0
    assert all(m.in_cart and not m.cart_error for m in ms)
    assert any("Created the Beatport cart" in x for x in logs) and any("Beatport shows 3 items" in x for x in logs)
    logs = fill(page, ms, CART)  # again: found, and nothing is unticked
    assert state(page, site)[CART] == ["1", "2", "3"]
    assert any("Using your Beatport cart" in x for x in logs) and sum("already in" in x for x in logs) == 3


def test_shortened_names_hidden_inputs_and_a_list_that_closes(page, site):
    setup(page, site, ("lumberjvcks_deep_cuts_17_17", ["9"]), (CART, []), variant="B")
    ms = tracks(site, 1, 2)
    fill(page, ms, CART)
    st = state(page, site)
    assert st[CART] == ["1", "2"] and st["lumberjvcks_deep_cuts_17_17"] == ["9"] and st["buy clicks"] == 0
    assert all(m.in_cart for m in ms)


def test_a_track_in_the_wrong_lookalike_cart_is_taken_back_out(page, site):
    setup(page, site, ("lumberjvcks_deep_cuts_17_17", ["9"]), (CART, []), variant="B", reverse=True)
    ms = tracks(site, 1, 2)
    logs = fill(page, ms, CART)
    st = state(page, site)
    assert st["lumberjvcks_deep_cuts_17_17"] == ["9"] and st[CART] == []
    assert not any(m.in_cart for m in ms) and "taken back out" in ms[0].cart_error
    assert any("Stopped adding" in x for x in logs) and ms[1].cart_error is None


def test_menuitemcheckbox_rows_and_a_div_arrow(page, site):
    setup(page, site, (CART, ["2"]), variant="C")
    ms = tracks(site, 1, 2, 3)
    fill(page, ms, CART)
    assert sorted(state(page, site)[CART]) == ["1", "2", "3"] and all(m.in_cart for m in ms)


def test_tracks_you_own_are_skipped(page, site):
    setup(page, site, (CART, []))
    ms = tracks(site, "owned1", "owned2", 3)
    fill(page, ms, CART)
    assert state(page, site)[CART] == ["3"]
    assert [m.in_cart for m in ms] == [False, False, True] and "no buy button" in ms[0].cart_error


def test_stops_and_saves_the_page_when_there_is_no_cart_list(page, site, tmp_path):
    setup(page, site, (CART, []), variant="E")
    ms = tracks(site, 1, 2, 3)
    logs = fill(page, ms, CART, debug=tmp_path)
    assert state(page, site)[CART] == [] and any("Stopped adding" in x for x in logs)
    assert ms[0].cart_error and ms[2].cart_error is None
    snap = json.loads((tmp_path / "beatport-track-page.json").read_text())
    assert (tmp_path / "beatport-track-page.png").exists()
    assert [c["text"] for c in snap["controls"] if c["picked"] == "data-tc-buy"] == ["$1.49"]


def test_default_cart_presses_buy(page, site):
    setup(page, site, main=["2"])
    ms = tracks(site, 1, 2)
    fill(page, ms, "")
    st = state(page, site)
    assert st["Main Cart"] == ["2", "1"] and st["buy clicks"] == 1


def test_long_names_are_cut_to_what_beatport_allows(page, site):
    setup(page, site)
    long = CART + "_and_a_much_longer_suffix_here"
    fill(page, tracks(site, 1), long)
    assert state(page, site)[long[:40]] == ["1"]


def test_stops_after_five_failures_in_a_row_but_not_for_tracks_you_own(page, site):
    setup(page, site, (CART, []))
    gone = [f"{site}/nothing-here-{i}.html" for i in range(6)]  # pages without a buy button or Download
    ms = tracks(site, 1, "owned1", "owned2", "owned3", "owned4", "owned5", 2)
    ms += [BeatportMatch(track_id=900 + i, url=u, artists="A", name=f"Gone {i}") for i, u in enumerate(gone)]
    ms += tracks(site, 3)
    logs = fill(page, ms, CART)
    assert state(page, site)[CART] == ["1", "2"]  # five owned tracks in a row don't stop it
    assert all("you own it already" in m.cart_error for m in ms[1:6])
    assert [bool(m.cart_error) for m in ms[7:]] == [True] * 5 + [False, False]  # stopped after the fifth
    assert any("the last 5 tracks all failed" in x for x in logs)


def test_a_logged_out_window_stops_at_once_and_says_how_to_log_in(page, site, monkeypatch):
    monkeypatch.setattr(B, "CARTS_URL", f"{site}/home.html?next=/account/carts")  # where Beatport sends you
    asked, ms = [], tracks(site, 1)
    with pytest.raises(B.NotLoggedIn, match="track-curator login"):
        B.fill_cart(ms, Window(page), cart_name=CART, log=lambda *_: None, ask=asked.append)
    assert len(asked) == 1 and not ms[0].in_cart  # no second prompt to make the cart by hand


def test_logged_out_and_logged_in_pages_are_told_apart(page, site):
    page.goto(f"{site}/home.html")  # "Log In" on the page, no carts in the header
    assert B.logged_out(page)
    setup(page, site)
    page.goto(f"{site}/carts.html")
    assert not B.logged_out(page)


def test_one_login_for_a_cart_per_episode(page, site):
    setup(page, site)
    first, second = tracks(site, 1, 2), tracks(site, 3)
    asked, logs = [], []
    B.fill_carts([("viper_radio_001", first), ("viper_radio_002", second)], Window(page), log=logs.append,
                 ask=asked.append)
    st = state(page, site)
    assert st["viper_radio_001"] == ["1", "2"] and st["viper_radio_002"] == ["3"]
    assert st["Main Cart"] == [] and st["buy clicks"] == 0
    assert len(asked) == 1  # one login prompt for every cart
    assert [m.cart for m in first + second] == ["viper_radio_001", "viper_radio_001", "viper_radio_002"]
    assert "Cart 2 of 2: viper_radio_002 (1 track)" in logs
    assert "All carts: 3 of 3 tracks are in their carts." in logs


def test_a_slow_save_is_waited_for_before_the_next_track(page, site):
    setup(page, site, slowSave=1500)  # the box shows ticked at once, the save lands 1.5 s later
    ms = tracks(site, 1, 2, 3)
    fill(page, ms, CART)
    assert state(page, site)[CART] == ["1", "2", "3"] and all(m.in_cart for m in ms)


def test_a_save_beatport_refuses_is_not_counted(page, site):
    setup(page, site, (CART, []), slowSave=200, saveFails=True)
    ms = tracks(site, 1, 2)
    logs = fill(page, ms, CART)
    assert state(page, site)[CART] == [] and not any(m.in_cart for m in ms)
    assert all("Beatport didn't save it" in m.cart_error for m in ms)
    assert any("HTTP 500" in x for x in logs)


def test_tracks_missing_from_the_count_are_checked_and_added_again(page, site):
    setup(page, site, (CART, []), slowSave=200, loseOnce=["2"])  # the first save of track 2 is lost
    ms = tracks(site, 1, 2, 3)
    logs = fill(page, ms, CART)
    assert sorted(state(page, site)[CART]) == ["1", "2", "3"] and all(m.in_cart for m in ms)
    assert any("Beatport shows 2 items in " + CART + ", not 3" in x for x in logs)
    assert any("added again: A - T2" in x for x in logs)
    assert any("Checked again: 2 were in the cart, 1 was added again." in x for x in logs)


def test_other_carts_that_change_are_named(page, site):
    setup(page, site, (CART, []), alsoMain=True)  # every tick lands in Main Cart too
    logs = fill(page, tracks(site, 1, 2), CART)
    assert any("Other carts changed while filling: Main Cart (0 to 2 items)" in x for x in logs)
    logs = fill(page, tracks(site, 1), CART)
    assert any("= already in " + CART + ": A - T1 (also in Main Cart)" in x for x in logs)


# -- like beatport.com: cart data from the API, boxes that never show it (variant R) ----------


@pytest.fixture
def real_like(monkeypatch):
    monkeypatch.setattr(B, "TRUST_BOXES", False)
    monkeypatch.setattr(B, "DATA_WAIT", 15)


def test_the_cart_data_decides_what_to_click(page, site, real_like):
    setup(page, site, (CART, []), variant="R")
    api((CART, [1]))
    ms = tracks(site, 1, 2, 3)
    logs = fill(page, ms, CART)
    assert API["carts"][100]["tracks"] == [1, 2, 3] and API["posts"] == 2 and API["deletes"] == 0
    assert all(m.in_cart and m.cart == CART for m in ms)
    assert "  = already in " + CART + ": A - T1" in logs  # left alone, its page never opened
    assert any("Beatport has 3 of this cart's 3 tracks in " + CART + " (3 items in all, 1 before this run)." in x
               for x in logs)


def test_a_click_that_takes_a_track_out_puts_it_back(page, site, real_like):
    setup(page, site, (CART, []), variant="R", pageKnows=[2])  # the page knows 2 is in; the data we see doesn't
    api((CART, [2]), hide=[2])
    ms = tracks(site, 2)
    logs = fill(page, ms, CART)
    assert API["carts"][100]["tracks"] == [2] and API["deletes"] == 1 and API["posts"] == 1
    assert ms[0].in_cart and any("the click took it out; put back in" in x for x in logs)


def test_a_lost_save_is_found_in_the_cart_data_and_added_again(page, site, real_like):
    setup(page, site, (CART, []), variant="R")
    api((CART, []), drop=[3])
    ms = tracks(site, 2, 3)
    logs = fill(page, ms, CART)
    assert sorted(API["carts"][100]["tracks"]) == [2, 3] and all(m.in_cart for m in ms)
    assert any("is missing 1 track added just now: adding it again" in x for x in logs)
    assert "  + " + CART + ", added again: A - T3" in logs


def test_two_carts_with_the_same_name_are_skipped(page, site, real_like):
    setup(page, site, (CART, []), ("other_cart", []), variant="R")
    api((CART, []), (CART, []), ("other_cart", []))
    a, b = tracks(site, 1), tracks(site, 2)
    logs = []
    B.fill_carts([(CART, a), ("other_cart", b)], Window(page), log=logs.append, ask=lambda _: None)
    assert any("more than one cart called " + CART in x for x in logs)
    assert not a[0].in_cart and "2 carts called" in a[0].cart_error and API["carts"][102]["tracks"] == [2]


def test_no_cart_data_means_no_clicks(page, site, real_like, monkeypatch):
    monkeypatch.setattr(B, "DATA_WAIT", 1)
    setup(page, site, (CART, []))  # variant A: no cart data, and beatport.com's boxes can't be trusted
    ms = tracks(site, 1)
    with pytest.raises(B.CartPageError, match="didn't load what is in your carts"):
        fill(page, ms, CART)
    assert state(page, site)[CART] == [] and not ms[0].in_cart


def test_tracks_you_bought_before_are_skipped_without_stopping(page, site, real_like):
    owned = [11, 12, 13, 14, 15, 16]  # more than MAX_FAILS_IN_ROW in a row
    setup(page, site, (CART, []), variant="R", owned=owned)
    api((CART, []), owned=owned)
    ms = tracks(site, *owned, 2)
    logs = fill(page, ms, CART)
    assert API["carts"][100]["tracks"] == [2] and ms[-1].in_cart
    assert all(B.OWNED in m.cart_error and not m.in_cart for m in ms[:-1])
    assert not any("Stopped" in x for x in logs) and state(page, site)["buy clicks"] == 0  # never answered "Yes"
