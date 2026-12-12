"""Your SoundCloud likes since a date, kept by genre tag, as a run's tracks (--sc-likes)."""
import itertools
import json
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from test_pipeline import FakeHttp
from track_curator import config
from track_curator.inputs import Request
from track_curator.likes import (Likes, cart_name, genre_match, like_day, like_entry, matches_tag, parse_day,
                                 parse_tags, profile_url, tag_list)
from track_curator.matching import beatport_candidate, judge, parse_spec
from track_curator.models import BeatportMatch
from track_curator.pipeline import Curator, Options
from track_curator.report import write_all
from track_curator.soundcloud import SoundCloud

TODAY = date(2026, 12, 11)
TAGS = ["DnB", "Drum and Bass", "Drum & Bass"]

# -- which tags the run is keyed by ------------------------------------------------------


def test_tags_from_the_command_line():
    assert parse_tags(["DnB, Drum and Bass, Drum & Bass"]) == TAGS
    assert parse_tags(["[DnB, Drum and Bass]", "Drum & Bass", " dnb "]) == TAGS  # brackets, repeats, case
    assert parse_tags([]) == [] and parse_tags([" , ", "[]"]) == []


def test_soundcloud_tag_lists():
    assert tag_list('dnb "drum and bass" liquid "Drum & Bass"') == ["dnb", "drum and bass", "liquid", "Drum & Bass"]
    assert tag_list('neuro soundcloud:source=iphone geo:lat=1.2 "jump up"') == ["neuro", "jump up"]
    assert tag_list("") == [] and tag_list(None) == []


DNB = ["Drum & Bass", "drum and bass", "Drum and Bass", "Drum'n'Bass", "Drum 'n' Bass", "Drum ’n’ Bass", "drum n bass",
       "Drum n' Bass", "Drum&Bass", "drum-and-bass", "Drum+Bass", "DrumNBass", "drumandbass", "DnB", "DNB", "dnb",
       "#dnb", "D&B", "D'n'B", "d n b", "Liquid Drum & Bass", "Liquid DnB", "Drum & Bass / Jungle", "DNB/Jungle",
       "Neurofunk DnB", "drum and base"]
NOT_DNB = ["Dubstep", "Drumstep", "Bass House", "Bass", "Drum", "Jungle", "Neurofunk", "Deep House", "Dance & EDM",
           "Drum Corps", "Bass and Drums", "Deep Night Beats", "and", "", None]


@pytest.mark.parametrize("value", DNB)
def test_every_spelling_of_drum_and_bass_is_caught(value):
    assert matches_tag("Drum and Bass", value) and matches_tag("Drum & Bass", value)
    # The abbreviation can't see inside a word run together, but the spelled-out tags can.
    assert matches_tag("DnB", value) == (value not in ("DrumNBass", "drumandbass"))
    assert matches_tag("D&B", value) == matches_tag("DnB", value)


@pytest.mark.parametrize("value", NOT_DNB)
def test_other_genres_are_not(value):
    assert not any(matches_tag(t, value) for t in TAGS + ["D&B"])


def test_tags_name_genres_by_their_words():
    assert matches_tag("House", "Tech House") and not matches_tag("House", "Lighthouse")
    assert matches_tag("Dubstep", "Melodic Dubstep") and not matches_tag("Dub", "Dubstep")
    assert matches_tag("Electronic Dance Music", "EDM") and matches_tag("EDM", "electronic dance music")
    assert not matches_tag("Uk Garage", "Ukulele") and not matches_tag("Trap", "Trapped")


def test_the_genre_or_a_tag_has_to_match():
    t = {"genre": "Dubstep", "tag_list": 'neuro "Drum & Bass"'}
    assert genre_match(TAGS, t) == "tag: Drum & Bass"
    assert genre_match(TAGS, {"genre": "Liquid Funk", "tag_list": "dnb"}) == "tag: dnb"
    assert genre_match(TAGS, {"genre": "DnB", "tag_list": "drum&bass"}) == "genre: DnB"  # the genre is named first
    assert genre_match(TAGS, {"genre": "Dubstep", "tag_list": "riddim"}) == ""
    assert genre_match(TAGS, {"genre": None, "tag_list": None}) == ""


# -- dates, names and whose likes ---------------------------------------------------------


@pytest.mark.parametrize("text", ["2026-07-01", "2026/07/01", "2026-7-1", "7/1/2026", "07/01/2026", "7/1", "July 1",
                                  "july 1st", "Jul 1 2026", "July 1, 2026", "1 July 2026"])
def test_start_dates(text):
    assert parse_day(text, TODAY) == date(2026, 7, 1)


def test_start_dates_without_a_year_are_the_last_one_that_has_been():
    assert parse_day("12/25", TODAY) == date(2025, 12, 25) and parse_day("Dec 11", TODAY) == TODAY


@pytest.mark.parametrize("text", ["2026-13-01", "yesterday", "", "2027-01-01", "31/12/2026"])
def test_dates_that_dont_work(text):
    with pytest.raises(ValueError):
        parse_day(text, TODAY)


def test_a_like_counts_on_the_day_it_was_made_where_you_are():
    chicago = ZoneInfo("America/Chicago")
    assert like_day("2026-07-01T03:00:00Z", chicago) == date(2026, 6, 30)  # 10 PM on June 30 in Chicago
    assert like_day("2026-07-01T05:00:00Z", chicago) == date(2026, 7, 1)
    assert like_day("2026/07/01 05:00:00 +0000", chicago) == date(2026, 7, 1)  # SoundCloud's older format
    assert like_day("", chicago) is None and like_day(None) is None and like_day("soon") is None


def test_cart_names():
    assert cart_name(TAGS, date(2026, 7, 1), TODAY) == "sc-likes-DnB-2026-07-01-2026-12-11"
    assert cart_name(["Drum & Bass"], date(2026, 7, 1), TODAY) == "sc-likes-Drum_and_Bass-2026-07-01-2026-12-11"
    assert cart_name(["Música Electrónica"], date(2026, 7, 1), TODAY) == "sc-likes-Musica_Electronica-2026-07-01-2026-12-11"
    assert cart_name([], date(2026, 7, 1), TODAY) == "sc-likes-all-2026-07-01-2026-12-11"


@pytest.mark.parametrize("text", ["seth", "@seth", "soundcloud.com/seth", "https://soundcloud.com/seth",
                                  "https://soundcloud.com/seth/likes", "https://m.soundcloud.com/seth?si=x",
                                  "http://www.soundcloud.com/seth/"])
def test_profile_links(text):
    assert profile_url(text) == "https://soundcloud.com/seth"


@pytest.mark.parametrize("text", ["", "https://example.com/seth", "soundcloud.com/", "two words"])
def test_bad_profile_links(text):
    with pytest.raises(ValueError):
        profile_url(text)


# -- turning a liked upload into a tracklist line ---------------------------------------------


_ids = itertools.count(1)


def up(title: str, user: str = "UKF", **kw) -> dict:
    n = next(_ids)
    return {"id": n, "kind": "track", "title": title, "user": {"username": user},
            "permalink_url": f"https://soundcloud.com/x/upload-{n}", "description": "", **kw}


@pytest.mark.parametrize("title,user,meta,artist,name", [
    ("Netsky - Memory Lane", "Hospital Records", "", "Netsky", "Memory Lane"),
    ("PREMIERE: Netsky - Memory Lane (Clip) [Hospital Records]", "UKF", "", "Netsky", "Memory Lane"),
    ("Exclusive Premiere: Hedex - Pressure [Free DL]", "UKF", "", "Hedex", "Pressure"),
    ("[FREE DL] Hedex - Pressure", "Hedex", "", "Hedex", "Pressure"),
    ("Bou - Taking Over Me (Preview)", "Bou", "", "Bou", "Taking Over Me"),
    ("Bou - Taking Over Me - Clip", "Bou", "", "Bou", "Taking Over Me"),
    ("Sub Focus - Siren (Dimension Remix) [VIP] [OUT NOW]", "Sub Focus", "", "Sub Focus", "Siren (Dimension Remix) [VIP]"),
    ("Memory Lane", "Netsky", "", "Netsky", "Memory Lane"),
    ("Memory Lane", "Hospital Records", "Netsky", "Netsky", "Memory Lane"),
    ("Siren", "SUB FOCUS OFFICIAL", "", "SUB FOCUS", "Siren"),
    ("Sub Focus 'Siren'", "UKF", "", "Sub Focus", "Siren"),
    ('Sub Focus "Siren" (Extended Mix)', "UKF", "", "Sub Focus", "Siren (Extended Mix)"),
    ("Rock 'n' Roll", "Bou", "", "Bou", "Rock 'n' Roll"),
    # a release's name in brackets is not the track's
    ("Lexed, Jrace & Albert White - Sliding (Annual 2027 Sampler 2)", "Hospital Records", "",
     "Lexed, Jrace & Albert White", "Sliding"),
    ("MXTR - Gimme That (Future Fire Vol.10)", "Future Fire", "", "MXTR", "Gimme That"),
    ("Bou - Taking Over Me (Taking Over Me EP)", "Bou", "", "Bou", "Taking Over Me"),
    ("Bou - Taking Over Me (Album Version)", "Bou", "", "Bou", "Taking Over Me (Album Version)"),
    ("Grafix - Up (Way Down)", "Grafix", "", "Grafix", "Up (Way Down)"),
    ("The Prototypes - Chicago 2046", "The Prototypes", "", "The Prototypes", "Chicago 2046"),
    # a version after a dash keeps out of the ft. tail; a ft. in the artist moves to the title
    ("Swedish House Mafia - One (Your Name) Ft. Pharrell Williams - 5X BOOTLEG", "5X", "",
     "Swedish House Mafia", "One (Your Name) Ft. Pharrell Williams (5X BOOTLEG)"),
    ("Odd Mob (feat. Lizzy Land) - Never Alone (DAYNAMIX Remix)", "DAYNAMIX", "",
     "Odd Mob", "Never Alone (DAYNAMIX Remix) (feat. Lizzy Land)"),
    ("[IVY] - Vertigo", "Hospital Records", "", "[IVY]", "Vertigo"),  # an artist in brackets
    ("[Hospital] [FREE DL] Hedex - Pressure", "UKF", "", "Hedex", "Pressure"),
])
def test_like_entries(title, user, meta, artist, name):
    t = up(title, user, publisher_metadata={"artist": meta} if meta else None)
    e = like_entry(t, 3, date(2026, 11, 2))
    assert (e.artist, e.title) == (artist, name)
    assert (e.position, e.timestamp, e.raw, e.source) == (3, "2026-11-02", title, "soundcloud likes")


@pytest.mark.parametrize("title,result,ok", [
    # the release's numbers made "numbers in the title differ"
    ("Lexed, Jrace & Albert White - Sliding (Annual 2027 Sampler 2)",
     {"name": "Sliding", "mix": "Original Mix", "artists": ["Lexed", "Jrace", "Albert White"]}, True),
    ("MXTR - Gimme That (Future Fire Vol.10)", {"name": "Gimme That", "mix": "Original Mix", "artists": ["MXTR"]}, True),
    # a bootleg is not the original it flips
    ("Swedish House Mafia - One (Your Name) Ft. Pharrell Williams - 5X BOOTLEG",
     {"name": "One (Your Name)", "mix": "Original Mix", "artists": ["Swedish House Mafia", "Pharrell Williams"]}, False),
    ("Odd Mob (feat. Lizzy Land) - Never Alone (DAYNAMIX Remix)",
     {"name": "Never Alone", "mix": "DAYNAMIX Remix", "artists": ["Odd Mob", "Lizzy Land"], "remixers": ["DAYNAMIX"]},
     True),
])
def test_liked_titles_on_beatport(title, result, ok):
    e = like_entry(up(title), 1, date(2026, 11, 2))
    assert judge(parse_spec(e.artist, e.title), beatport_candidate(result)).ok is ok


# -- reading the likes from SoundCloud --------------------------------------------------------


class LikesApi:
    """Answers api-v2 calls for a profile and its likes, a page at a time."""

    def __init__(self, pages: list[list[dict]]):
        self.pages, self.calls = pages, []

    def json(self, url, params=None, cache=True, **kw):
        self.calls.append((url, dict(params or {}), cache))
        if url.endswith("/resolve"):
            return {"kind": "user", "id": 42, "username": "Seth", "permalink_url": "https://soundcloud.com/seth"}
        n = int(url.rsplit("page=", 1)[1]) if "page=" in url else 0
        assert url.startswith("https://api-v2.soundcloud.com/users/42/track_likes"), url
        more = n + 1 < len(self.pages)
        return {"collection": self.pages[n],
                "next_href": f"https://api-v2.soundcloud.com/users/42/track_likes?page={n + 1}" if more else None}


def like(when: str, track: dict) -> dict:
    return {"created_at": when, "kind": "like", "track": track}


def test_likes_are_read_fresh_a_page_at_a_time():
    api = LikesApi([[like("2026-12-01T10:00:00Z", up("A - One"))], [like("2026-11-01T10:00:00Z", up("B - Two"))]])
    sc = SoundCloud(api, client_id="x" * 32)
    pages = list(sc.like_pages(42))
    assert [[x["track"]["title"] for x in p] for p in pages] == [["A - One"], ["B - Two"]]
    assert all(cache is False for _, _, cache in api.calls)  # a new like changes every page
    assert api.calls[0][1]["limit"] == 200 and api.calls[1][0].endswith("?page=1")


def dnb(title: str, **kw) -> dict:
    return up(title, genre="Drum & Bass", **kw)


class LikesSC:
    """A profile's likes plus the SoundCloud search and download the run uses."""

    def __init__(self):
        self.queries, self.resolved = [], []
        self.paid = dnb("Gamma - Paid One", purchase_url="https://www.beatport.com/track/paid-one/5",
                        purchase_title="Buy on Beatport")
        self.free = dnb("Alpha - Free Thing", downloadable=True)
        self.gated = up("Beta - Gated", genre="Liquid Funk", tag_list='dnb "liquid"',
                        purchase_url="https://hypeddit.com/b/g", purchase_title="Free Download")
        self.other = up("Delta - Wobble", genre="Dubstep", tag_list="riddim")
        self.mix = dnb("Epsilon - Summer Mix 2026", duration=3_600_000)
        self.old_only_here = dnb("Zeta - First Day", purchase_url="")
        self.elsewhere = dnb("Eta - Shared Tune")
        self.free_copy = up("Eta - Shared Tune [FREE DOWNLOAD]", "Eta", downloadable=True)
        self.pages = [
            [like("2026-12-10T18:00:00Z", self.paid), like("2026-11-01T12:00:00Z", self.free),
             like("2026-10-01T12:00:00Z", self.gated), like("2026-09-01T12:00:00Z", self.other),
             like("2026-08-01T12:00:00Z", self.mix), like("2026-07-20T12:00:00Z", self.elsewhere)],
            [like("2026-07-01T12:00:00Z", self.old_only_here), like("2026-06-30T12:00:00Z", dnb("Theta - Too Early"))],
            [like("2026-05-01T12:00:00Z", dnb("Iota - Way Too Early"))],
        ]
        self.pages_read = 0

    def resolve(self, url):
        self.resolved.append(url)
        return {"kind": "user", "id": 42, "username": "Seth", "permalink_url": "https://soundcloud.com/seth"}

    def user(self, url):
        return self.resolve(url)

    def like_pages(self, user_id):
        assert user_id == 42
        for p in self.pages:
            self.pages_read += 1
            yield p
        raise AssertionError("read past the start date")

    def search_tracks(self, q, limit=20):
        self.queries.append(q)
        return [self.free_copy] if "Shared Tune" in q else []

    def download_url(self, t):
        return "https://files.example/free.wav"


class HintBP:
    def __init__(self):
        self.asked = []

    def match(self, entry, hint=None):
        self.asked.append((entry.display, hint))
        if hint:
            return BeatportMatch(track_id=5, url=hint, artists=entry.artist, name=entry.title, price="$1.49",
                                 reason="linked from its SoundCloud upload"), ""
        if entry.artist == "Zeta":
            return BeatportMatch(track_id=8, url="https://www.beatport.com/track/first-day/8", artists="Zeta",
                                 name="First Day", price="$1.29"), ""
        return None, "Beatport: nothing in the top 10"


def likes(tags=TAGS) -> Likes:
    return Likes(user_url="https://soundcloud.com/seth", since=date(2026, 7, 1), until=TODAY, tags=list(tags))


def curator(tmp_path: Path) -> Curator:
    cur = Curator(Options(out_dir=tmp_path), http=FakeHttp(), log=lambda *_: None)
    cur.sc, cur.bp = LikesSC(), HintBP()
    return cur


class BootlegSC(LikesSC):
    """Likes that are bootlegs: one a free download, one not."""

    def __init__(self):
        super().__init__()
        self.free_boot = dnb("Daniel Allan - Gloss (DUPPY33 BOOTLEG)", downloadable=True)
        self.paid_boot = dnb("SKRILLEX, ISOxo - FUZE (PIRAPUS BOOTLEG)", purchase_url="https://www.beatport.com/track/fuze/9")
        self.pages = [[like("2026-11-02T12:00:00Z", self.free_boot), like("2026-11-01T12:00:00Z", self.paid_boot),
                       like("2026-10-01T12:00:00Z", self.paid)], [like("2026-06-01T12:00:00Z", dnb("Theta - Too Early"))]]


def test_bootlegs_are_free_downloads_only(tmp_path: Path):
    cur = curator(tmp_path)
    cur.sc = BootlegSC()
    lk = likes()
    res = cur.run([Request(query=lk.cart_name, likes=lk)], raw=[lk.request], cart_name=lk.cart_name)
    by = {t.entry.display: t for t in res.tracks}
    assert by["Daniel Allan - Gloss (DUPPY33 BOOTLEG)"].status == "downloaded"
    fuze = by["SKRILLEX, ISOxo - FUZE (PIRAPUS BOOTLEG)"]
    assert fuze.status == "not_found" and fuze.beatport is None
    assert any("bootleg" in n and "Beatport" in n for n in fuze.notes)
    assert [d for d, _ in cur.bp.asked] == ["Gamma - Paid One"]  # neither bootleg went to Beatport
    assert any("FUZE" in q for q in cur.sc.queries)  # but a free copy of it was looked for


def test_a_likes_run(tmp_path: Path):
    cur = curator(tmp_path)
    lk = likes()
    res = cur.run([Request(query=lk.cart_name, likes=lk)], raw=[lk.request], cart_name=lk.cart_name)
    ep = res.episodes[0]
    assert ep.label == "SoundCloud likes 2026-07-01 to 2026-12-11" and ep.tracklist_source == "soundcloud likes"
    assert ep.soundcloud_url == "https://soundcloud.com/seth/likes" and ep.soundcloud_title == "Seth's likes"
    assert cur.sc.pages_read == 3  # the third page is all older than the start date, so reading stops there
    assert [(e.position, e.timestamp, e.display) for e in ep.tracks] == [
        (1, "2026-12-10", "Gamma - Paid One"), (2, "2026-11-01", "Alpha - Free Thing"), (3, "2026-10-01", "Beta - Gated"),
        (4, "2026-07-20", "Eta - Shared Tune"), (5, "2026-07-01", "Zeta - First Day")]
    notes = " | ".join(ep.notes)
    assert "7 likes from 2026-07-01 to 2026-12-11, 5 kept" in notes
    assert "left out 1 liked mix" in notes and "Epsilon - Summer Mix 2026" in notes
    assert "other genres liked then: Dubstep 1" in notes

    by = {t.entry.display: t for t in res.tracks}
    assert by["Alpha - Free Thing"].status == "downloaded" and (tmp_path / "downloads" / "Alpha - Free Thing.wav").exists()
    assert by["Beta - Gated"].status == "gate" and by["Beta - Gated"].free_download.url == "https://hypeddit.com/b/g"
    assert by["Gamma - Paid One"].status == "beatport" and by["Gamma - Paid One"].beatport.track_id == 5
    assert ("Gamma - Paid One", "https://www.beatport.com/track/paid-one/5") in cur.bp.asked  # its upload's buy link
    assert by["Zeta - First Day"].status == "beatport"
    # A free copy elsewhere on SoundCloud beats buying it; the liked upload stays the one linked.
    eta = by["Eta - Shared Tune"]
    assert eta.status == "downloaded" and eta.soundcloud_url == cur.sc.elsewhere["permalink_url"]
    assert any("free from another upload" in n for n in eta.notes)
    # Free likes need no search; the others are searched only for a free copy.
    assert not [q for q in cur.sc.queries if "Free Thing" in q or "Gated" in q]
    assert by["Gamma - Paid One"].notes[0] == "genre: Drum & Bass" and by["Beta - Gated"].notes[0] == "tag: dnb"
    assert by["Gamma - Paid One"].soundcloud_url == cur.sc.paid["permalink_url"]

    page = write_all(res, tmp_path)["html"].read_text()
    assert "sc-likes-DnB-2026-07-01-2026-12-11" in page and "2026-12-10" in page and "Seth&#x27;s likes" in page


def test_without_tags_every_like_counts(tmp_path: Path):
    cur = curator(tmp_path)
    res = cur.run([Request(query="x", likes=likes(tags=[]))])
    assert "Delta - Wobble" in [e.display for e in res.episodes[0].tracks]
    assert "Epsilon - Summer Mix 2026" not in [e.display for e in res.episodes[0].tracks]  # mixes never


def test_no_likes_at_all_says_so(tmp_path: Path):
    cur = curator(tmp_path)
    cur.sc.pages = [[]]
    cur.sc.like_pages = lambda uid: iter(cur.sc.pages)
    ep = cur.run([Request(query="x", likes=likes())]).episodes[0]
    assert ep.tracks == [] and any("SoundCloud lists no likes" in n for n in ep.notes)


# -- the command line -------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path: Path, monkeypatch):
    """track-curator against the fake sites, with its settings in tmp_path."""
    import track_curator.cli as cli_mod
    import track_curator.pipeline as pipeline

    class FakeCurator(Curator):
        def __init__(self, opts, http=None, log=print):
            super().__init__(opts, http=FakeHttp(), log=log)
            self.sc, self.bp = LikesSC(), HintBP()

    monkeypatch.setattr(pipeline, "Curator", FakeCurator)
    monkeypatch.setattr(cli_mod, "Http", lambda **_: FakeHttp())
    monkeypatch.setattr(config, "PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli_mod, "today", lambda: TODAY)
    runs = iter(range(100))

    def run(*args):
        out = tmp_path / f"run{next(runs)}"
        code = cli_mod.main(["run", *args, "--out", str(out), "--no-open"])
        return code, (json.loads((out / "result.json").read_text()) if (out / "result.json").exists() else None)

    run.main = cli_mod.main
    return run


def test_cli_likes_run(cli, tmp_path: Path, monkeypatch):
    import track_curator.cli as cli_mod

    got = []
    monkeypatch.setattr(cli_mod, "_cart", lambda groups, debug_dir=None: got.append(
        [(name, [m.track_id for m in ms]) for name, ms in groups]))
    code, data = cli("--sc-likes", "2026-07-01", "--tags", "DnB, Drum and Bass, Drum & Bass",
                     "--sc-user", "https://soundcloud.com/seth/likes", "--cart")
    assert code == 0 and data["cart_name"] == "sc-likes-DnB-2026-07-01-2026-12-11"
    assert data["requests"] == ["SoundCloud likes of Seth from 2026-07-01 to 2026-12-11, tags: DnB, Drum and Bass, Drum & Bass"]
    assert got == [[("sc-likes-DnB-2026-07-01-2026-12-11", [5, 8])]]
    assert json.loads((tmp_path / "config.json").read_text()) == {"soundcloud_user": "https://soundcloud.com/seth"}

    code, data = cli("--sc-likes", "July 1", "--tags", "[Drum & Bass, DnB]")  # the profile is remembered
    assert code == 0 and data["cart_name"] == "sc-likes-Drum_and_Bass-2026-07-01-2026-12-11"
    code, data = cli("--sc-likes", "2026-07-01", "--tags", "DnB", "--cart-name", "my likes")
    assert code == 0 and data["cart_name"] == "my likes"


def test_cli_likes_checks(cli, tmp_path: Path, capsys):
    assert cli("--sc-likes", "2026-07-01", "--tags", "DnB")[0] == 2  # whose likes?
    assert "--sc-user" in capsys.readouterr().err
    assert cli("--sc-likes", "someday", "--sc-user", "seth")[0] == 2
    assert cli("--sc-likes", "2026-07-01", "--sc-user", "https://example.com/seth")[0] == 2
    assert cli("[Viper Radio, 1-3]", "--sc-likes", "2026-07-01", "--sc-user", "seth")[0] == 2
    assert cli("--sc-likes", "2026-07-01", "--sc-user", "seth", "--per-episode")[0] == 2
    assert cli("--sc-likes", "2026-07-01", "--sc-user", "seth", "--offline")[0] == 2
    assert cli("[Viper Radio, 1-3]", "--tags", "DnB")[0] == 2  # --tags only goes with --sc-likes
    assert not (tmp_path / "config.json").exists()  # nothing was remembered from runs that didn't start


def test_cli_tracklist_previews_the_likes(cli, capsys):
    assert cli.main(["tracklist", "--sc-likes", "2026-07-01", "--tags", "DnB", "--sc-user", "seth"]) == 0
    out = capsys.readouterr().out
    assert "## SoundCloud likes 2026-07-01 to 2026-12-11  [soundcloud likes]" in out
    assert "  1. [2026-12-10] Gamma - Paid One  (genre: Drum & Bass)" in out
    assert "  3. [2026-10-01] Beta - Gated  (tag: dnb)" in out
    assert "other genres liked then: Dubstep 1" in out


def test_smaller_pages_if_soundcloud_wants_them():
    import requests

    class Picky(LikesApi):
        def json(self, url, params=None, cache=True, **kw):
            if (params or {}).get("limit") == 200:
                self.calls.append((url, dict(params), cache))
                raise requests.HTTPError("400 Client Error: Bad Request for url", response=type("R", (), {"status_code": 400})())
            return super().json(url, params, cache, **kw)

    api = Picky([[like("2026-12-01T10:00:00Z", up("A - One"))]])
    assert [len(p) for p in SoundCloud(api, client_id="x" * 32).like_pages(42)] == [1]
    assert [c[1]["limit"] for c in api.calls] == [200, 50]


def test_likes_without_a_day_are_named(tmp_path: Path):
    cur = curator(tmp_path)
    cur.sc.pages = [[{"kind": "like", "track": dnb("Kappa - No Date")}] + cur.sc.pages[0]] + cur.sc.pages[1:]
    ep = cur.run([Request(query="x", likes=likes())]).episodes[0]
    assert "1 likes came without the day they were made, so they were left out" in ep.notes
    assert "Kappa - No Date" not in [e.display for e in ep.tracks]
