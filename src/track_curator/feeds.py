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


def notes_text(s: str) -> str:
    """An episode description (HTML: "<br />" lines, "<p>" paragraphs, &amp;) as plain text lines."""
    s = re.sub(r"(?i)<br\s*/?>|</?(?:p|div|li|ul|ol|h\d)\b[^>]*>", "\n", s or "")
    return html.unescape(re.sub(r"<[^>]+>", "", s))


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


class Podcasts:
    """Tracklists from shows' podcast feeds. Never raises: a feed that can't be found or read
    is logged once and then treated as having no tracklists."""

    def __init__(self, http: Http, url: str = "", log: Callable[[str], None] = print):
        self.http = http
        self.url = url  # --feed: this feed, whatever the show
        self.log = log
        self._feeds: dict[str, Optional[list[FeedItem]]] = {}  # show -> its feed's items

    def episode(self, show: str, number: int) -> FeedEpisode:
        """The feed item for episode `number` of `show`, with the tracks its notes list."""
        items = self._items(show)
        if not items:
            return FeedEpisode()
        named = [it for it in items if has_name(it.title, show)]
        hits = [it for it in (named or items) if episode_number(it.title, show) == number]
        best = FeedEpisode()
        for it in hits:
            for text in it.notes:
                tracks = parse_notes(text, show)
                if not best.title or len(tracks) > len(best.tracks):
                    best = FeedEpisode(it.title, tracks)
        return best

    def _items(self, show: str) -> Optional[list[FeedItem]]:
        key = self.url or show
        if key not in self._feeds:
            self._feeds[key] = None
            try:
                url = self.url or self.find(show)
                if url:
                    title, items = read_feed(self.http.text(url))
                    self.log(f"  Podcast feed {title or url}: {len(items)} episodes ({url})")
                    self._feeds[key] = items
                else:
                    self.log(f"  No podcast feed for {show!r} in Apple's podcast directory")
            except Exception as e:
                self.log(f"  ! couldn't read the podcast feed for {show!r}: {_first_line(e)}")
        return self._feeds[key]

    def find(self, show: str) -> str:
        """The feed of the podcast in Apple's directory whose name carries the show's name."""
        data = self.http.json(DIRECTORY, params={"media": "podcast", "entity": "podcast", "term": show, "limit": 25})
        best, best_key = "", None
        for r in data.get("results") or []:
            name, feed = r.get("collectionName") or "", r.get("feedUrl") or ""
            if not feed or not has_name(name, show):
                continue
            key = (similarity(show, name), r.get("trackCount") or 0)
            if best_key is None or key > best_key:
                best, best_key = feed, key
        return best


def _first_line(e: Exception) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:200]
