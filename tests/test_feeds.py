"""The show's podcast feed as a tracklist source: its episode notes list the tracks that the
SoundCloud upload's description often doesn't. The notes below copy the layouts of the real
Viper Radio feed (numbered "1.", numbered "1 ", unnumbered with en dashes, segment headings)."""
import re
from pathlib import Path

import pytest
import requests

from test_playlist import PLAYLIST_URL, PlaylistSC, playlist, upload
from test_pipeline import FakeBP, FakeHttp, FakeTL
from track_curator.feeds import Podcasts, notes_text, read_feed
from track_curator.http import Http, _xml_encoding
from track_curator.inputs import parse_request
from track_curator.pipeline import Curator, Options
from track_curator.tracklist_parser import parse_notes

WJ = "\u2060"  # the feed numbers lines "1.<WJ> <WJ>Artist": word joiners around the space

EP_050 = (
    "60mins of freshest, epic & cutting edge Drum & Bass from the Viper Recordings camp, with exclusives and the "
    "latest releases from the label - hosted by Killerhertz.<br /><br />"
    f"1.{WJ} {WJ}Matrix & Futurebound - Magnetic Eyes<br /> 2.{WJ} {WJ}Killerhertz - Rise<br />"
    f"3.{WJ} {WJ}Crissy Criss - Dance<br />4.{WJ} {WJ}‘Future Fire’ Futurebound - Bloodlines<br /><br />"
    "‘In The Mix’: Mollie Collins<br />5. Mollie Collins - Bad Habits<br />"
)
EP_062 = (
    "Killer Hertz Presents Viper Radio Episode 062<br /><br />"
    "Viper Radio Episode 062 lands with Killer Hertz at the controls &amp; a fresh batch of exclusives.<br /><br />"
    "1 Killer Hertz X Macky Gee X Virus Syndicate - Oh Yeah<br />2 Teddy Killerz &amp; Rouman - Bassface<br />"
    "3 Dossa &amp; Locuzzed - Hardcore<br />(Modest Intentions remix)<br />4 Mozey_Richter Scale_ft 2Shy MC<br />"
    "This week’s Future’s Fire comes from Futurebound and it is a big one - trust us on this one, it is huge<br />"
    "MXTR - In The Mix<br />5 Brigsy - Mash It Up<br />6 DAYNAMIX - ID<br />"
)
EP_061 = (
    "Futurebound – Bloodlines<br />Matrix &amp; Futurebound – Magnetic Eyes<br />&gt;&gt; Pirapus – BODY DROP<br />"
    "<br />‘Future Fire’ - Future Fire Volume.10 feature<br /><br />‘In The Mix’ - Daynamix<br />"
    "1 DAYNAMIX - ID<br />2 Jrace &amp; Albert White - Horizon<br />"
)
EP_054 = "’Dossa' takes the reigns for Viper Radio Episode 054, with new Viper releases.<br /><br />-"

FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:content="http://purl.org/rss/1.0/modules/content/">
<channel><title>Futurebound presents Viper Radio</title><itunes:author>Viper Recordings</itunes:author>
<item><title>Killer Hertz Presents Viper Radio Episode 062</title>
  <description><![CDATA[{EP_062}]]></description><itunes:summary><![CDATA[{EP_062}]]></itunes:summary></item>
<item><title>Futurebound Presents Viper Radio Episode 061</title><description><![CDATA[{EP_061}]]></description></item>
<item><title>Dossa Presents Viper Radio Episode 054</title><description><![CDATA[{EP_054}]]></description></item>
<item><title>Killerhertz presents: Viper Radio Episode 050</title>
  <description><![CDATA[Killerhertz takes over.]]></description><itunes:summary><![CDATA[{EP_050}]]></itunes:summary></item>
<item><title>Viper Presents: Best Of 2024 (Episode 050 bonus)</title><description><![CDATA[1. Wrong - Show<br />2. Wrong - Again<br />3. Not - This]]></description></item>
</channel></rss>"""


def lines(text, show="Viper Radio"):
    return [(e.position, e.display, e.is_id) for e in parse_notes(notes_text(text), show)]


def test_numbered_notes_with_hidden_characters_headings_and_a_label():
    assert lines(EP_050) == [(1, "Matrix & Futurebound - Magnetic Eyes", False), (2, "Killerhertz - Rise", False),
                             (3, "Crissy Criss - Dance", False), (4, "Futurebound - Bloodlines", False),
                             (5, "Mollie Collins - Bad Habits", False)]


def test_bare_numbers_wrapped_lines_segments_and_sentences():
    assert lines(EP_062) == [
        (1, "Killer Hertz X Macky Gee X Virus Syndicate - Oh Yeah", False), (2, "Teddy Killerz & Rouman - Bassface", False),
        (3, "Dossa & Locuzzed - Hardcore (Modest Intentions remix)", False), (4, "Brigsy - Mash It Up", False),
        (5, "DAYNAMIX - ID", True)]


def test_unnumbered_en_dash_lines_then_a_numbered_guest_mix():
    assert [d for _, d, _ in lines(EP_061)] == [
        "Futurebound - Bloodlines", "Matrix & Futurebound - Magnetic Eyes", "Pirapus - BODY DROP",
        "DAYNAMIX - ID", "Jrace & Albert White - Horizon"]


def test_notes_without_a_tracklist_give_nothing():
    assert lines(EP_054) == []
    assert lines("Two lines - only<br />A - B") == []  # fewer than three tracks is not a tracklist


def test_a_number_is_a_track_number_only_when_the_lines_count():
    assert [d for _, d, _ in lines("Matrix - Pulse<br />4 Strings - Day Time<br />Hazard - Cloud Drift")] == [
        "Matrix - Pulse", "4 Strings - Day Time", "Hazard - Cloud Drift"]
    assert [d for _, d, _ in lines("1 Matrix - Pulse<br />2 4 Strings - Day Time<br />3 Hazard - Cloud Drift")] == [
        "Matrix - Pulse", "4 Strings - Day Time", "Hazard - Cloud Drift"]


def test_twice_escaped_notes_ids_written_i_d_and_labels_after_a_stray_dot():
    notes = notes_text("1. Dan Lee &amp;amp; Blvck Crowz - Visuals<br />2. Bmotion - i.d<br />"
                       "3. DC Breaks &amp; Prolix - I.D.<br />12. .\"Future Fire' Kanine - Bloodstream")
    got = [(e.artist, e.title, e.is_id) for e in parse_notes(notes, "Viper Radio")]
    assert got == [("Dan Lee & Blvck Crowz", "Visuals", False), ("Bmotion", "i.d", True),
                   ("DC Breaks & Prolix", "I.D.", True), ("Kanine", "Bloodstream", False)]


def test_two_numbered_tracks_on_one_line_are_split():
    assert [d for _, d, _ in lines("18. A - One<br />19. B - Two 20. C - Three<br />21. D - Four")] == [
        "A - One", "B - Two", "C - Three", "D - Four"]


def test_read_feed():
    title, items = read_feed(FEED)
    assert title == "Futurebound presents Viper Radio" and len(items) == 5
    assert items[0].title == "Killer Hertz Presents Viper Radio Episode 062" and len(items[0].notes) == 2
    assert "1 Killer Hertz X Macky Gee X Virus Syndicate - Oh Yeah\n" in items[0].notes[0]  # <br /> and &amp; read
    with pytest.raises(ValueError, match="entities"):
        read_feed('<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel/></rss>')


OLD_SHOW = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Viper Radio</title>
<item><title>Viper Recordings Podcast 050 - Hosted by Miss Trouble</title>
  <description><![CDATA[1. Wrong - One<br />2. Wrong - Two<br />3. Wrong - Three<br />4. Wrong - Four<br />5. Wrong - Five<br />6. Wrong - Six]]></description></item>
<item><title>Viper Radio (Xmas Special)</title><description><![CDATA[1. Xmas - One<br />2. Xmas - Two<br />3. Xmas - Three]]></description></item>
</channel></rss>"""


class FeedHttp:
    """Apple's podcast directory and the feeds it lists for "Viper Radio"."""

    FEEDS = {
        "https://feeds.example/viper.xml": FEED,
        "https://feedpress.example/viperpodcast": OLD_SHOW,  # an older podcast called just "Viper Radio"
        "https://example.com/other.xml": FEED.replace("Viper Radio", "Something Else"),
    }

    def __init__(self):
        self.calls = []

    def json(self, url, params=None, **kw):
        self.calls.append(url)
        assert params["term"] == "Viper Radio" and params["media"] == "podcast"
        return {"results": [
            {"collectionName": "Viper Radio Hour", "feedUrl": "https://example.com/other.xml", "trackCount": 3},
            {"collectionName": "Futurebound presents Viper Radio", "feedUrl": "https://feeds.example/viper.xml",
             "trackCount": 62},
            {"collectionName": "Futurebound presents Viper Radio", "trackCount": 62},  # no feed listed
            {"collectionName": "Viper Radio", "feedUrl": "https://feedpress.example/viperpodcast", "trackCount": 43},
            {"collectionName": "Viper-Oceania Mix Sessions", "feedUrl": "https://hearthis.example/viper.xml"}]}

    def text(self, url, **kw):
        self.calls.append(url)
        return self.FEEDS[url]


def test_podcasts_find_the_feed_and_the_episode():
    log = []
    pods = Podcasts(FeedHttp(), log=log.append)
    ep = pods.episode("Viper Radio", 50)
    # from the show's feed, not the older podcast whose name is exactly "Viper Radio", nor the "Best Of" bonus
    assert ep.title == "Killerhertz presents: Viper Radio Episode 050"
    assert [t.display for t in ep.tracks][:2] == ["Matrix & Futurebound - Magnetic Eyes", "Killerhertz - Rise"]
    assert pods.episode("Viper Radio", 62).tracks and not pods.episode("Viper Radio", 54).tracks
    assert pods.episode("Viper Radio", 54).title == "Dossa Presents Viper Radio Episode 054"
    assert pods.episode("Viper Radio", 7).title == ""
    assert pods.http.calls.count("https://itunes.apple.com/search") == 1  # looked up once
    assert pods.http.calls.count("https://feeds.example/viper.xml") == 1  # each feed read once
    assert any("Futurebound presents Viper Radio: 5 episodes, 4 of them numbered" in m for m in log)


def test_every_podcast_with_the_show_name_is_read_closest_first():
    assert Podcasts(FeedHttp()).find("Viper Radio") == [
        "https://feedpress.example/viperpodcast", "https://feeds.example/viper.xml", "https://example.com/other.xml"]


def test_a_given_feed_is_used_as_is():
    http = FeedHttp()
    ep = Podcasts(http, url="https://feeds.example/viper.xml").episode("Viper Radio", 62)
    assert len(ep.tracks) == 5 and http.calls == ["https://feeds.example/viper.xml"]
    # its items count even when no title carries the show's name
    plain = re.sub(r"<title>[^<]*Viper Radio Episode (\d+)</title>", r"<title>Episode \1</title>", FEED)
    http.FEEDS = {"https://feeds.example/plain.xml": plain}
    assert len(Podcasts(http, url="https://feeds.example/plain.xml").episode("Viper Radio", 62).tracks) == 5
    assert not Podcasts(http).episode("Viper Radio", 12).title  # the old show's "Podcast 012" isn't Viper Radio #12


TWINS = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Futurebound presents Viper Radio</title>
<item><title>Futurebound presents: Viper Radio 030</title><description><![CDATA[A - Thirty<br />B - Thirty<br />C - Thirty]]></description></item>
<item><title>V O E present: Viper Radio 028</title><description><![CDATA[A - Voe<br />B - Voe<br />C - Voe]]></description></item>
<item><title>Futurebound presents: Viper Radio 028</title><description><![CDATA[A - Fb<br />B - Fb<br />C - Fb<br />D - Fb]]></description></item>
<item><title>Futurebound presents: Viper Radio 027</title><description><![CDATA[A - Seven<br />B - Seven<br />C - Seven]]></description></item>
<item><title>Futurebound presents: Viper Radio 027</title><description><![CDATA[A - Seven<br />B - Seven<br />C - Seven]]></description></item>
</channel></rss>"""


def twins(**kw) -> Podcasts:
    http = FeedHttp()
    http.FEEDS = {"https://feeds.example/twins.xml": TWINS}
    return Podcasts(http, url="https://feeds.example/twins.xml", **kw)


def test_an_episode_the_feed_numbered_like_its_neighbour_is_found_by_its_title():
    pods = twins()
    ep = pods.episode("Viper Radio", 29, title="V O E Present: Viper Radio Episode 029")
    assert (ep.title, ep.number, ep.tracks[0].title) == ("V O E present: Viper Radio 028", 28, "Voe")
    # #28 itself: of the two items numbered 028, the one named like its upload (not the longer list)
    ep = pods.episode("Viper Radio", 28, title="Futurebound presents: Viper Radio Episode 028")
    assert (ep.title, ep.number) == ("Futurebound presents: Viper Radio 028", None)
    assert pods.episode("Viper Radio", 28).title == "Futurebound presents: Viper Radio 028"  # no title: most tracks


def test_no_neighbour_is_taken_without_a_clear_title_match():
    pods = twins()
    assert not pods.episode("Viper Radio", 29).title  # no upload title to go by
    assert not pods.episode("Viper Radio", 29, title="Dossa presents Viper Radio 029").title  # neither host
    def without(n: str) -> Podcasts:
        pods = Podcasts(FeedHttp(), url="https://feeds.example/twins.xml")
        pods.http.FEEDS = {"https://feeds.example/twins.xml": re.sub(rf"<item><title>[^<]*{n}</title>.*?</item>\n", "",
                                                                     TWINS, flags=re.S)}
        return pods

    # 027 twice under one title is the same episode posted twice, not a misnumbered #28
    assert not without("028").episode("Viper Radio", 28, title="Futurebound presents: Viper Radio Episode 028").title
    # only the number before counts: the genuine #28 is never taken for a missing #27
    assert not without("027").episode("Viper Radio", 27, title="Futurebound presents: Viper Radio Episode 027").title


def test_a_run_notes_when_the_feed_numbered_the_episode_differently(tmp_path: Path):
    cur = _curator(tmp_path)
    cur.sc.pl = playlist(upload(29, "V O E Present: Viper Radio Episode 029", "Out now"))
    cur.feeds = twins(log=lambda *_: None)
    req = parse_request("[Viper Radio, 29]")
    req.url = PLAYLIST_URL
    ep = cur.run([req]).episodes[0]
    assert ep.tracklist_source == "podcast" and ep.podcast_title == "V O E present: Viper Radio 028"
    assert "the podcast feed numbers this episode 28; matched by its title" in ep.notes


def test_a_feed_that_cant_be_read_is_logged_once_and_never_raises():
    class Down:
        def json(self, *a, **k):
            raise ConnectionError("itunes.apple.com unreachable")

    log = []
    pods = Podcasts(Down(), log=log.append)
    assert not pods.episode("Viper Radio", 50).tracks and not pods.episode("Viper Radio", 51).tracks
    assert len(log) == 1 and "itunes.apple.com unreachable" in log[0]

    class OneDown(FeedHttp):
        def text(self, url, **kw):
            if "feedpress" in url:
                raise ConnectionError("feedpress is down")
            return super().text(url)

    log = []
    assert Podcasts(OneDown(), log=log.append).episode("Viper Radio", 50).tracks  # the other feeds still count
    assert sum("feedpress is down" in m for m in log) == 1


def test_feeds_sent_without_a_charset_are_read_as_utf8():
    r = requests.Response()
    r.status_code, r.headers["content-type"], r.encoding = 200, "text/xml", "ISO-8859-1"  # what requests assumes
    r._content = '<?xml version="1.0"?><rss><channel><title>‘In The Mix’</title></channel></rss>'.encode()
    _xml_encoding(r)
    assert "‘In The Mix’" in r.text
    r2 = requests.Response()
    r2.status_code, r2.headers["content-type"], r2.encoding = 200, "text/html; charset=windows-1252", "windows-1252"
    r2._content = b"<html></html>"
    _xml_encoding(r2)
    assert r2.encoding == "windows-1252"  # a page that names its charset is left alone


# -- in a run -----------------------------------------------------------------------------


class CachedTL(FakeTL):
    """1001Tracklists with only the pages an earlier run fetched, when asked offline."""

    def __init__(self, cached=()):
        super().__init__()
        self.cached, self.offline = set(cached), []

    def search(self, q, n, show="", offline=False):
        self.offline.append(offline)
        url = f"https://www.1001tracklists.com/tracklist/v/viper-radio-{n:03d}.html"
        return url if not offline or url in self.cached else None

    def tracklist(self, url, offline=False):
        from track_curator.tracklist_parser import parse_tracklist
        from track_curator.tracklists1001 import NotCached

        self.offline.append(offline)
        if offline and url not in self.cached:
            raise NotCached(url)
        return parse_tracklist("1. Matrix & Futurebound - Magnetic Eyes\n2. Only - On 1001\n3. ID - ID", "1001tracklists")


def _curator(tmp_path: Path, **opts) -> Curator:
    cur = Curator(Options(out_dir=tmp_path, **opts), http=FakeHttp(), log=lambda *_: None)
    cur.sc, cur.tl, cur.bp = PlaylistSC(), CachedTL(), FakeBP()
    cur.sc.pl = playlist(
        upload(21, "Viper Radio 001", "Tracklist\n1. Alpha - Free Thing\n2. Gamma - Paid One\n3. Delta - Deep"),
        upload(162, "Killer Hertz Presents Viper Radio Episode 062", "Out now on Viper"))
    if cur.feeds:
        cur.feeds = Podcasts(FeedHttp(), log=lambda *_: None)
    return cur


def test_episodes_without_a_soundcloud_tracklist_read_the_podcast(tmp_path: Path):
    cur = _curator(tmp_path)
    req = parse_request("[Viper Radio, 1, 50, 62]")
    req.url = PLAYLIST_URL
    res = cur.run([req])
    got = {e.label: (e.tracklist_source, len(e.tracks), e.podcast_title) for e in res.episodes}
    assert got == {
        "Viper Radio #1": ("soundcloud", 3, ""),
        "Viper Radio #50": ("podcast", 5, "Killerhertz presents: Viper Radio Episode 050"),  # not in the playlist
        "Viper Radio #62": ("podcast", 5, "Killer Hertz Presents Viper Radio Episode 062"),
    }
    assert cur.tl.offline and all(cur.tl.offline)  # 1001Tracklists only from the cache: nothing there
    from track_curator.report import write_all

    assert "podcast: Killerhertz presents: Viper Radio Episode 050" in write_all(res, tmp_path)["html"].read_text()


def test_a_1001_page_fetched_earlier_adds_to_the_podcast_list(tmp_path: Path):
    cur = _curator(tmp_path)
    cur.tl.cached = {"https://www.1001tracklists.com/tracklist/v/viper-radio-062.html"}
    req = parse_request("[Viper Radio, 62]")
    req.url = PLAYLIST_URL
    ep = cur.run([req]).episodes[0]
    assert ep.tracklist_source == "podcast + 1001tracklists" and cur.tl.offline == [True, True]
    assert [t.display for t in ep.tracks][-1] == "Only - On 1001"  # added; the shared track isn't doubled
    assert [t.display for t in ep.tracks].count("Matrix & Futurebound - Magnetic Eyes") <= 1
    assert ep.tracklist_url_1001.endswith("viper-radio-062.html")


def test_no_feed_means_1001tracklists_as_before(tmp_path: Path):
    cur = _curator(tmp_path, use_feed=False)
    req = parse_request("[Viper Radio, 62]")
    req.url = PLAYLIST_URL
    ep = cur.run([req]).episodes[0]
    assert cur.feeds is None and ep.tracklist_source == "1001tracklists" and cur.tl.offline == [False, False]


def test_cli_feed_flags(monkeypatch, capsys):
    import track_curator.cli as cli
    import track_curator.pipeline as pipeline

    seen = []

    class FakeCurator(Curator):
        def __init__(self, opts, http=None, log=print):
            super().__init__(opts, http=FakeHttp(), log=log)
            seen.append(opts)
            self.sc, self.tl, self.bp = PlaylistSC(), FakeTL(), FakeBP()
            self.sc.pl = playlist(upload(162, "Killer Hertz Presents Viper Radio Episode 062", "Out now on Viper"))
            self.feeds = Podcasts(FeedHttp(), url=opts.feed_url, log=log) if opts.use_feed else None

    monkeypatch.setattr(pipeline, "Curator", FakeCurator)
    monkeypatch.setattr(cli, "Http", lambda **_: FakeHttp())
    args = ["tracklist", "[Viper Radio, 62]", "--sc-link", PLAYLIST_URL, "--no-1001"]
    assert cli.main(args + ["--feed", "https://feeds.example/viper.xml"]) == 0
    out = capsys.readouterr().out
    assert "## Viper Radio #62  [podcast]" in out and "   podcast: Killer Hertz Presents Viper Radio Episode 062" in out
    assert "  5. DAYNAMIX - ID  (ID)" in out and seen[-1].feed_url == "https://feeds.example/viper.xml"
    assert cli.main(args + ["--no-feed"]) == 0
    assert "## Viper Radio #62  [none]" in capsys.readouterr().out and not seen[-1].use_feed
    with pytest.raises(SystemExit):
        cli.main(args + ["--feed", "https://feeds.example/viper.xml", "--no-feed"])
