"""Podcast feeds: a show's own episode notes, which often list the tracks that the
description of its SoundCloud upload doesn't.

The feed is found in Apple's podcast directory by the show's name (or given with --feed),
and an episode is the feed item whose title carries the show's name and the episode's
number ("Killerhertz presents: Viper Radio Episode 050" is Viper Radio #50).
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Callable, Optional

from .episodes import episode_number
from .http import Http
from .models import TrackEntry
from .textmatch import has_name, similarity
from .tracklist_parser import parse_notes

DIRECTORY = "https://itunes.apple.com/search"  # Apple's podcast directory, which lists each feed
_NS = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "content": "http://purl.org/rss/1.0/modules/content/",
}


@dataclass
class FeedItem:
    title: str
    notes: list[str] = field(default_factory=list)  # its description(s), as plain text


@dataclass
class FeedEpisode:
    title: str = ""  # the feed item's exact title, "" when the feed has no such episode
    tracks: list[TrackEntry] = field(default_factory=list)
    number: Optional[int] = None  # the number in that title, when the feed numbered the episode wrongly


def notes_text(s: str) -> str:
    """An episode description (HTML: "<br />" lines, "<p>" paragraphs, &amp;) as plain text lines.
    Some feeds escape their HTML twice ("&amp;amp;"), so entities are read until none are left."""
    s = s or ""
    for _ in range(3):
        s = re.sub(r"(?i)<br\s*/?>|</?(?:p|div|li|ul|ol|h\d)\b[^>]*>", "\n", s)
        s = re.sub(r"<[^>]+>", "", s)
        t = html.unescape(s)
        if t == s:
            break
        s = t
    return s


def read_feed(xml: str) -> tuple[str, list[FeedItem]]:
    """The feed's title and its items. Feeds that declare XML entities are refused."""
    if re.search(r"<!ENTITY", xml, re.I):
        raise ValueError("the feed declares XML entities, so it isn't read")
    # The text is already decoded, so its declaration's encoding="..." no longer applies.
    root = ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", xml.lstrip("\ufeff")))
    channel = root.find("channel")
    title = (channel.findtext("title") if channel is not None else "") or ""
    items = []
    for it in root.iter("item"):
        notes = [it.findtext("description") or "", it.findtext("content:encoded", namespaces=_NS) or "",
                 it.findtext("itunes:summary", namespaces=_NS) or ""]
        items.append(FeedItem(title=(it.findtext("title") or "").strip(),
                              notes=[notes_text(n) for n in notes if n.strip()]))
    return title.strip(), items


MAX_FEEDS = 4  # podcasts read per show, of those Apple's directory lists under its name
RENUMBERED_MATCH = 80  # how alike titles must be to take an item that carries another number


def _title_score(a: str, b: str) -> float:
    """How alike two episode titles are, apart from their numbers."""
    return similarity(re.sub(r"\d+", " ", a), re.sub(r"\d+", " ", b))


class Podcasts:
    """Tracklists from shows' podcast feeds. Never raises: a feed that can't be found or read
    is logged once and then treated as having no tracklists.

    Several podcasts can carry a show's name ("Viper Radio" is also an older podcast called
    just that), so every one the directory lists under the name is read, and an episode comes
    from whichever feed has an item with the show's name and that number in its title (the
    one whose notes list the most tracks, if several do).
    """

    def __init__(self, http: Http, url: str = "", log: Callable[[str], None] = print):
        self.http = http
        self.url = url  # --feed: this feed, whatever the show
        self.log = log
        self._feeds: dict[str, list[list[FeedItem]]] = {}  # show -> the items of each of its feeds

    def episode(self, show: str, number: int, title: str = "") -> FeedEpisode:
        """The feed item for episode `number` of `show`, with the tracks its notes list.

        `title` is the episode's own title (its SoundCloud upload's). When several items carry
        the number, the one whose title is closest to it wins, then the one listing the most
        tracks. When none carries it but two different items carry the number before it (the
        previous title copied without changing the number: "V O E present: Viper Radio 028"
        beside "Futurebound presents: Viper Radio 028", while the upload is "V O E Present:
        Viper Radio Episode 029"), the one whose title is clearly the closest is taken, and
        FeedEpisode.number says what the feed called it.
        """
        exact, near = [], []
        for items in self._read(show):
            pool = [it for it in items if has_name(it.title, show)]
            if self.url and not pool:  # a feed given with --feed is the show's, whatever its titles say
                pool = items
            nums = [episode_number(it.title, show) for it in pool]
            for it, m in zip(pool, nums):
                if m == number:
                    exact.append(it)
                elif title and m == number - 1:
                    twins = [o for o, k in zip(pool, nums) if k == m and o is not it]
                    if twins:
                        near.append((it, twins, m))
        if exact or not near:
            return self._best(exact, show, title)
        score = {id(it): _title_score(title, it.title) for it, twins, _ in near for it in [it, *twins]}
        it, twins, m = max(near, key=lambda n: score[id(n[0])])
        if score[id(it)] >= RENUMBERED_MATCH and all(score[id(it)] - score[id(t)] >= 10 for t in twins):
            ep = self._best([it], show, title)
            ep.number = m
            return ep
        return FeedEpisode()

    @staticmethod
    def _best(items: list[FeedItem], show: str, title: str) -> FeedEpisode:
        best, best_key = FeedEpisode(), None
        for it in items:
            for text in it.notes:
                tracks = parse_notes(text, show)
                key = (round(_title_score(title, it.title)) if title else 0, len(tracks))
                if best_key is None or key > best_key:
                    best, best_key = FeedEpisode(it.title, tracks), key
        return best

    def _read(self, show: str) -> list[list[FeedItem]]:
        key = self.url or show
        if key in self._feeds:
            return self._feeds[key]
        self._feeds[key] = []
        try:
            urls = [self.url] if self.url else self.find(show)
        except Exception as e:
            self.log(f"  ! couldn't look up {show!r} in Apple's podcast directory: {_first_line(e)}")
            return []
        if not urls:
            self.log(f"  No podcast feed for {show!r} in Apple's podcast directory")
        for url in urls:
            try:
                title, items = read_feed(self.http.text(url))
            except Exception as e:
                self.log(f"  ! couldn't read the podcast feed {url}: {_first_line(e)}")
                continue
            numbered = sum(1 for it in items
                           if (self.url or has_name(it.title, show)) and episode_number(it.title, show) is not None)
            self.log(f"  Podcast feed {title or url}: {len(items)} episodes, {numbered} of them numbered "
                     f"{show} episodes ({url})")
            self._feeds[key].append(items)
        return self._feeds[key]

    def find(self, show: str) -> list[str]:
        """The feeds of the podcasts in Apple's directory whose names carry the show's name,
        closest name first."""
        data = self.http.json(DIRECTORY, params={"media": "podcast", "entity": "podcast", "term": show, "limit": 25})
        found = []
        for r in data.get("results") or []:
            name, feed = r.get("collectionName") or "", r.get("feedUrl") or ""
            if feed and has_name(name, show) and feed not in (f for _, f in found):
                found.append(((similarity(show, name), r.get("trackCount") or 0), feed))
        found.sort(key=lambda kf: kf[0], reverse=True)
        return [f for _, f in found[:MAX_FEEDS]]


def _first_line(e: Exception) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:200]
