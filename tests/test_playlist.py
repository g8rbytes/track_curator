"""SoundCloud playlists as the list of mixes to read (--sc-link .../sets/...)."""
import json
from pathlib import Path

import pytest

from test_pipeline import FakeBP, FakeHttp, FakeSC, FakeTL
from track_curator.episodes import episode_number, find_playlist
from track_curator.inputs import Request, parse_request
from track_curator.pipeline import Curator, Options
from track_curator.soundcloud import SoundCloud, is_playlist_url

PLAYLIST_URL = "https://soundcloud.com/funkergreg/sets/viper-radio"


def upload(tid: int, title: str, description: str = "") -> dict:
    return {"id": tid, "kind": "track", "title": title, "user": {"id": 77, "username": "funkergreg"},
            "permalink_url": f"https://soundcloud.com/funkergreg/upload-{tid}", "duration": 3_600_000,
            "description": description}


def playlist(*tracks: dict, title: str = "Viper Radio") -> dict:
    return {"kind": "playlist", "id": 500, "title": title, "permalink_url": PLAYLIST_URL, "tracks": list(tracks)}


# -- reading the playlist from SoundCloud ------------------------------------------------


class ApiHttp:
    """Answers SoundCloud API calls from canned data."""

    def __init__(self, resolved: dict, full: list[dict]):
        self.resolved, self.full, self.calls = resolved, full, []

    def json(self, url, params=None, cache=True, **kw):
        self.calls.append((url, dict(params or {})))
        if url.endswith("/resolve"):
            return self.resolved
        if url.endswith("/tracks"):
            ids = {int(x) for x in params["ids"].split(",")}
            return [t for t in reversed(self.full) if t["id"] in ids]  # in no particular order
        raise AssertionError(url)


def test_playlist_fetches_every_track_in_order():
    full = [upload(i, f"Viper Radio {i:03d}") for i in range(1, 61)]
    stubs = [full[0], full[1]] + [{"id": t["id"], "kind": "track"} for t in full[2:]] + [{"id": 999, "kind": "track"}]
    stubs.append({"id": 2, "kind": "track"})  # listed twice
    http = ApiHttp(playlist(*stubs), full)
    pl = SoundCloud(http, client_id="x").playlist(PLAYLIST_URL + "?si=abc&utm_source=clipboard")
    assert [t.get("title") for t in pl["tracks"]] == [f"Viper Radio {i:03d}" for i in range(1, 61)] + [None]
    assert pl["tracks"][-1] == {"id": 999, "kind": "track", "unavailable": True}  # deleted or private
    asked = [p["ids"].count(",") + 1 for u, p in http.calls if u.endswith("/tracks")]
    assert asked == [50, 11]  # 50 ids per request
    assert http.calls[0][1]["url"] == PLAYLIST_URL  # share-link junk dropped


def test_playlist_urls():
    assert is_playlist_url(PLAYLIST_URL) and is_playlist_url(PLAYLIST_URL + "?si=1")
    assert is_playlist_url("https://m.soundcloud.com/a/sets/b/s-SeCrEt")
    assert not is_playlist_url("https://soundcloud.com/lumberjvck/deepcuts020")
    assert not is_playlist_url("https://soundcloud.com/lumberjvck/sets")


def test_part_numbers_give_way_to_the_episode_number():
    assert episode_number("Viper Radio 003 (Part 1)") == 3
    assert episode_number("Part 2 of Episode 12") == 12
    assert episode_number("Part 1 - Viper Radio 45") == 45
    assert episode_number("Deep Cuts Part 2") == 2


# -- picking the mixes -------------------------------------------------------------------


NUMBERED = playlist(
    upload(11, "Viper Radio 002 - Futurebound"),
    upload(10, "Viper Radio 001 - Futurebound & Matrix"),
    upload(12, "Viper Radio 003 (Part 1)"),
    upload(13, "Viper Radio 003 (Part 2)"),
    upload(14, "Viper Radio Christmas Special"),
    upload(15, "Viper Radio 007"),
    {"id": 16, "kind": "track", "unavailable": True},
)


def test_range_picks_episodes_by_the_number_in_their_title():
    log = []
    eps = find_playlist(NUMBERED, parse_request("[Viper Radio, 1-4]"), log=log.append)
    assert [(e.label, e.number, e.soundcloud_title) for e in eps] == [
        ("Viper Radio #1", 1, "Viper Radio 001 - Futurebound & Matrix"),
        ("Viper Radio #2", 2, "Viper Radio 002 - Futurebound"),
        ("Viper Radio #3 (1/2)", 3, "Viper Radio 003 (Part 1)"),
        ("Viper Radio #3 (2/2)", 3, "Viper Radio 003 (Part 2)"),
        ("Viper Radio #4", 4, ""),
    ]
    assert eps[0].description == "" and eps[0].soundcloud_url.endswith("/upload-10")
    assert eps[-1].notes == ["not in the playlist"]  # 1001Tracklists is still asked for it
    text = "\n".join(log)
    assert "has 6 uploads (1 more SoundCloud no longer serves)" in text
    assert "no upload in the playlist is episode 4" in text
    assert "Left out 2 uploads that are not episode 1-4: Viper Radio Christmas Special; Viper Radio 007" in text


def test_no_range_takes_every_upload_in_playlist_order():
    eps = find_playlist(NUMBERED, Request(query=""), log=lambda *_: None)
    assert [(e.label, e.number) for e in eps] == [
        ("Viper Radio #2", 2), ("Viper Radio #1", 1),
        ("Viper Radio 003 (Part 1)", 3), ("Viper Radio 003 (Part 2)", 3),
        ("Viper Radio Christmas Special", None), ("Viper Radio #7", 7),
    ]


def test_titles_without_numbers_count_positions():
    pl = playlist(upload(1, "Futurebound live from London"), upload(2, "Matrix & Futurebound in the mix"),
                  upload(3, "Viper Radio with Dossa & Locuzzed"))
    log = []
    eps = find_playlist(pl, parse_request("[Viper Radio, 2-5]"), log=log.append)
    assert [(e.label, e.number, e.soundcloud_title) for e in eps] == [
        ("Viper Radio #2", None, "Matrix & Futurebound in the mix"),
        ("Viper Radio #3", None, "Viper Radio with Dossa & Locuzzed"),
    ]  # no number for 1001Tracklists: a position isn't an episode number
    assert "the playlist has only 3 uploads, so 4-5 are left out" in "\n".join(log)
    assert [e.label for e in find_playlist(pl, Request(query=""), log=lambda *_: None)] == [
        "Futurebound live from London", "Matrix & Futurebound in the mix", "Viper Radio with Dossa & Locuzzed"]


# -- whole runs ----------------------------------------------------------------------------


class PlaylistSC(FakeSC):
    def __init__(self):
        super().__init__()
        self.pl = playlist(
            upload(21, "Viper Radio 001", "Tracklist\n1. Alpha - Free Thing\n2. Gamma - Paid One\n3. Delta - Deep"),
            upload(22, "Viper Radio 002", "Tracklist\n1. Gamma - Paid One\n2. Beta - Gated\n3. Epsilon - Fresh"),
            upload(23, "Viper Radio 003", "Recorded live, no tracklist"),
        )

    def resolve(self, url):
        if "/sets/" not in url:
            return super().resolve(url)
        self.resolved.append(url)
        return {**self.pl, "tracks": [self.pl["tracks"][0]] + [{"id": t["id"], "kind": "track"} for t in self.pl["tracks"][1:]]}

    def playlist(self, url, resolved=None):
        assert resolved and resolved["kind"] == "playlist"  # the link isn't resolved twice
        return self.pl


def _curator(tmp_path: Path) -> Curator:
    cur = Curator(Options(out_dir=tmp_path), http=FakeHttp(), log=lambda *_: None)
    cur.sc, cur.tl, cur.bp = PlaylistSC(), FakeTL(), FakeBP()
    return cur


def test_run_reads_each_mix_in_the_playlist(tmp_path: Path):
    from track_curator.report import write_all

    cur = _curator(tmp_path)
    req = parse_request("[Viper Radio, 1-3]")
    req.url = PLAYLIST_URL + "?si=abc"
    res = cur.run([req], raw=["[Viper Radio, 1-3]"], cart_name="viper_radio_1_3")
    assert cur.sc.resolved == [PLAYLIST_URL]
    assert [(e.label, e.tracklist_source) for e in res.episodes] == [
        ("Viper Radio #1", "soundcloud"), ("Viper Radio #2", "soundcloud"), ("Viper Radio #3", "1001tracklists")]
    assert cur.tl.calls[0] == "Viper Radio 003"  # 1001Tracklists is searched by the exact upload title
    by = {t.entry.display: t for t in res.tracks}
    assert by["Gamma - Paid One"].status == "beatport" and "also in Viper Radio #2" in by["Gamma - Paid One"].notes
    assert [t.entry.display for t in res.tracks].count("Gamma - Paid One") == 1
    page = write_all(res, tmp_path)["html"].read_text()
    assert "Viper Radio #1 <span class=m>(Viper Radio 001)</span>" in page


@pytest.fixture
def cli_run(tmp_path: Path, monkeypatch):
    import track_curator.cli as cli
    import track_curator.pipeline as pipeline

    class FakeCurator(Curator):
        def __init__(self, opts, http=None, log=print):
            super().__init__(opts, http=FakeHttp(), log=lambda *_: None)
            self.sc, self.tl, self.bp = PlaylistSC(), FakeTL(), FakeBP()

    monkeypatch.setattr(pipeline, "Curator", FakeCurator)
    monkeypatch.setattr(cli, "Http", lambda **_: FakeHttp())

    runs = iter(range(100))

    def run(*args):
        out = tmp_path / f"run{next(runs)}"  # runs in the same minute would share a folder
        code = cli.main(["run", *args, "--out", str(out), "--no-open"])
        return code, (json.loads((out / "result.json").read_text()) if (out / "result.json").exists() else None)

    return run


def test_cli_playlist_runs_and_names(cli_run):
    code, data = cli_run("[Viper Radio, 1-2]", "--sc-link", PLAYLIST_URL)
    assert code == 0 and data["cart_name"] == "viper_radio_1_2"
    assert [e["label"] for e in data["episodes"]] == ["Viper Radio #1", "Viper Radio #2"]
    code, data = cli_run("--sc-link", PLAYLIST_URL)  # no request: every mix, named after the playlist
    assert code == 0 and data["cart_name"] == "viper_radio" and len(data["episodes"]) == 3
    code, data = cli_run(PLAYLIST_URL)  # the link alone works the same
    assert code == 0 and data["cart_name"] == "viper_radio" and data["requests"] == []


def test_cli_per_episode_carts(cli_run, monkeypatch):
    import track_curator.cli as cli

    got = []
    monkeypatch.setattr(cli, "_cart", lambda groups, debug_dir=None: got.append(
        [(name, [m.track_id for m in ms]) for name, ms in groups]))
    code, data = cli_run("[Viper Radio, 1-3]", "--sc-link", PLAYLIST_URL, "--cart", "--per-episode")
    assert code == 0 and data["per_episode"] is True and data["cart_name"] == ""
    assert got == [[("viper_radio_001", [5])]]  # Gamma - Paid One, which #2 plays too
    code, data = cli_run("[Viper Radio, 1-3]", "--sc-link", PLAYLIST_URL, "--per-episode", "--cart-name", "vr")
    assert code == 0 and data["per_episode"] is True and data["cart_name"] == "vr" and len(got) == 1  # no --cart
    with pytest.raises(SystemExit):
        cli_run("[Viper Radio, 1-3]", "--sc-link", PLAYLIST_URL, "--per-episode", "--default-cart")


def test_cli_playlist_checks(cli_run, tmp_path: Path, capsys):
    assert cli_run("[Viper Radio, 1-2]", "--sc-link", "https://soundcloud.com/a/one-mix")[0] == 2
    assert "needs a playlist link" in capsys.readouterr().err
    (tmp_path / "s.txt").write_text("A - B\n")
    assert cli_run("--sc-link", PLAYLIST_URL, "--setlist", str(tmp_path / "s.txt"))[0] == 2
    assert cli_run("--sc-link", PLAYLIST_URL, "--tracklist-url", "https://www.1001tracklists.com/tracklist/x.html")[0] == 2
    assert cli_run("[A]", "[B]", "--sc-link", PLAYLIST_URL)[0] == 2


def test_cli_tracklist_lists_the_playlist(monkeypatch, capsys):
    import track_curator.cli as cli
    import track_curator.pipeline as pipeline

    class FakeCurator(Curator):
        def __init__(self, opts, http=None, log=print):
            super().__init__(opts, http=FakeHttp(), log=log)
            self.sc, self.tl, self.bp = PlaylistSC(), FakeTL(), FakeBP()

    monkeypatch.setattr(pipeline, "Curator", FakeCurator)
    monkeypatch.setattr(cli, "Http", lambda **_: FakeHttp())
    assert cli.main(["tracklist", "--sc-link", PLAYLIST_URL, "--no-1001"]) == 0
    out = capsys.readouterr().out
    assert "## Viper Radio #1  [soundcloud]" in out and "Viper Radio 001  https://soundcloud.com/funkergreg/upload-21" in out
    assert "## Viper Radio #3  [none]" in out and "  1. Gamma - Paid One" in out
