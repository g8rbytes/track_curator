"""One Beatport cart per episode (--per-episode), and each Beatport track in one cart only."""
import glob
import json
from pathlib import Path

import pytest

import track_curator.beatport as B
from track_curator.beatport import episode_cart_name
from track_curator.models import BeatportMatch, CuratedTrack, Episode, TrackEntry
from track_curator.pipeline import RunResult, cart_groups, episode_carts, share_cart_state
from track_curator.report import write_all


def bp(i: int) -> BeatportMatch:
    return BeatportMatch(track_id=i, url=f"https://www.beatport.com/track/t/{i}", artists="A", name=f"T{i}", price="$1.49")


def track(ep: str, title: str, i=None) -> CuratedTrack:
    return CuratedTrack(entry=TrackEntry(1, "A", title), episode=ep, beatport=bp(i) if i else None,
                        status="beatport" if i else "not_found")


def viper() -> RunResult:
    eps = [Episode(label=f"Viper Radio #{n}", number=n, show="Viper Radio") for n in (1, 2, 3)]
    tracks = [track("Viper Radio #1", "One", 5), track("Viper Radio #1", "Two", 6),
              track("Viper Radio #2", "One (spelled another way)", 5),  # the same Beatport track
              track("Viper Radio #2", "Three", 7), track("Viper Radio #2", "Not on Beatport"),
              track("Viper Radio #3", "Two again", 6)]
    return RunResult(episodes=eps, tracks=tracks, requests=["[Viper Radio, 1-3]"], cart_name="viper_radio_1_3")


def ids(groups) -> list:
    return [(name, [m.track_id for m in ms]) for name, ms in groups]


def test_one_cart_per_episode_with_each_track_once():
    r = viper()
    assert ids(cart_groups(r, "", per_episode=True)) == [("viper_radio_001", [5, 6]), ("viper_radio_002", [7])]
    assert ids(cart_groups(r, "vr", per_episode=True)) == [("vr_001", [5, 6]), ("vr_002", [7])]
    assert ids(cart_groups(r, "", per_episode=True, only={6, 7})) == [("viper_radio_001", [6]), ("viper_radio_002", [7])]
    assert ids(cart_groups(r, "viper_radio_1_3")) == [("viper_radio_1_3", [5, 6, 7])]  # one cart: once there too


def test_cart_names_stay_short_and_never_repeat():
    assert episode_cart_name("viper_radio", 7) == "viper_radio_007"
    assert episode_cart_name("lumberjvcks_deep_cuts", 18) == "lumberjvcks_deep_018"
    assert len(episode_cart_name("x" * 40, 1234)) == B.CART_NAME_MAX
    eps = [Episode(label="Viper Radio #3 (1/2)", number=3, show="Viper Radio"),
           Episode(label="Viper Radio #3 (2/2)", number=3, show="Viper Radio"),  # two parts, one cart
           Episode(label="Viper Radio Christmas Special"),
           Episode(label="Viper Radio Christmas Special 2019"),
           Episode(label="Deep Cuts #7", number=7)]  # no show: it comes from the label
    assert episode_carts(RunResult(episodes=eps)) == {
        "Viper Radio #3 (1/2)": "viper_radio_003", "Viper Radio #3 (2/2)": "viper_radio_003",
        "Viper Radio Christmas Special": "viper_radio_christma",
        "Viper Radio Christmas Special 2019": "viper_radio_christ_2",
        "Deep Cuts #7": "deep_cuts_007"}


def test_a_repeat_shows_the_cart_its_track_went_in():
    r = viper()
    groups = cart_groups(r, "", per_episode=True)
    for name, ms in groups:
        for m in ms:
            m.in_cart, m.cart = True, name
    share_cart_state(r, groups)
    assert [t.beatport.cart if t.beatport else None for t in r.tracks] == [
        "viper_radio_001", "viper_radio_001", "viper_radio_001", "viper_radio_002", None, "viper_radio_001"]
    assert all(t.beatport.in_cart for t in r.tracks if t.beatport)


class Window:
    def __init__(self, page):
        self.page = page


class Page:
    url = "https://www.beatport.com/account/carts"

    def goto(self, url, **kw):
        pass

    def on(self, event, fn):
        pass

    def remove_listener(self, event, fn):
        pass

    def wait_for_timeout(self, ms):
        pass


def test_a_cart_that_cant_be_made_after_others_were_stops_the_rest(monkeypatch):
    made = iter([True, False])
    monkeypatch.setattr(B, "TRUST_BOXES", True)
    monkeypatch.setattr(B, "logged_out", lambda page: False)
    monkeypatch.setattr(B, "ensure_cart", lambda page, name, log, debug_dir: (name, next(made)))
    monkeypatch.setattr(B, "_header_carts", lambda page: [])
    monkeypatch.setattr(B, "_poll", lambda page, fn, seconds: fn())
    monkeypatch.setattr(B, "_add_here", lambda page, cart, *a, **k: "added")
    a, b, c = [bp(1)], [bp(2)], [bp(3)]
    asked, logs = [], []
    B.fill_carts([("x_001", a), ("x_002", b), ("x_003", c)], Window(Page()), log=logs.append, ask=asked.append)
    assert len(asked) == 1  # the login prompt only: nobody is asked to make x_002 by hand
    assert (a[0].in_cart, a[0].cart, b[0].in_cart, c[0].in_cart) == (True, "x_001", False, False)
    assert "  Not finished: x_002, x_003" in logs and "All carts: 1 of 3 tracks are in their carts." in logs


def test_cart_command_per_episode(tmp_path: Path, monkeypatch):
    import track_curator.cli as cli

    paths = write_all(viper(), tmp_path)
    got = []

    def fake_cart(groups, debug_dir=None):
        got.append(ids(groups))
        for name, ms in groups:
            for m in ms:
                m.in_cart, m.cart = True, name

    monkeypatch.setattr(cli, "_cart", fake_cart)
    assert cli.main(["cart", str(paths["json"]), "--per-episode"]) == 0
    assert got[-1] == [("viper_radio_001", [5, 6]), ("viper_radio_002", [7])]
    data = json.loads(paths["json"].read_text())
    assert data["per_episode"] is True and data["cart_name"] == ""  # named after the show, not the run
    assert [(t["beatport"] or {}).get("cart") for t in data["tracks"]] == [
        "viper_radio_001", "viper_radio_001", "viper_radio_001", "viper_radio_002", None, "viper_radio_001"]
    page = paths["html"].read_text()
    assert "2 carts from <strong>viper_radio_001</strong> to <strong>viper_radio_002</strong>" in page
    assert "in cart viper_radio_002" in page and "PER=true" in page and "' --per-episode'" in page

    assert cli.main(["cart", str(paths["json"]), "--only", "7"]) == 0  # the run remembers its carts
    assert got[-1] == [("viper_radio_002", [7])]
    assert cli.main(["cart", str(paths["json"]), "--no-per-episode"]) == 0  # one cart after all
    assert got[-1] == [("viper_radio_1_3", [5, 6, 7])]
    data = json.loads(paths["json"].read_text())
    assert data["per_episode"] is False and data["cart_name"] == "viper_radio_1_3"
    with pytest.raises(SystemExit):
        cli.main(["cart", str(paths["json"]), "--per-episode", "--default-cart"])


def test_the_report_counts_each_beatport_track_once(tmp_path: Path):
    sync_api = pytest.importorskip("playwright.sync_api")
    paths = write_all(viper(), tmp_path)
    with sync_api.sync_playwright() as pw:
        browser = None
        for kw in [{}] + [{"executable_path": p} for p in glob.glob("/opt/pw-browsers/chromium-*/chrome-linux*/chrome")]:
            try:
                browser = pw.chromium.launch(**kw)
                break
            except Exception:
                continue
        if browser is None:
            pytest.skip("no Chromium for Playwright")
        try:
            pg = browser.new_page()
            pg.goto(paths["html"].as_uri())
            assert pg.inner_text("#tot") == "3 checked · about $4.47"  # five checkboxes, three tracks
            pg.locator('input.bp[data-id="5"]').first.uncheck()
            assert pg.locator('input.bp[data-id="5"]:checked').count() == 0  # its repeat follows
            assert pg.inner_text("#tot") == "2 checked · about $2.98"
        finally:
            browser.close()


def test_a_cart_step_that_stops_early_still_records_what_went_in(tmp_path: Path, monkeypatch):
    import track_curator.cli as cli

    paths = write_all(viper(), tmp_path)

    def stops(groups, debug_dir=None):
        groups[0][1][0].in_cart, groups[0][1][0].cart = True, groups[0][0]
        raise B.NotLoggedIn(B.LOGGED_OUT)

    monkeypatch.setattr(cli, "_cart", stops)
    assert cli.main(["cart", str(paths["json"]), "--per-episode"]) == 1
    data = json.loads(paths["json"].read_text())
    assert [t["beatport"]["in_cart"] for t in data["tracks"] if t["beatport"]] == [True, False, True, False, False]
    assert data["per_episode"] is True
