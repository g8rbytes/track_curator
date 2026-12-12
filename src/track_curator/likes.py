"""Your SoundCloud likes as a run's tracklist (--sc-likes): the tracks you liked from a start date
through today whose genre or tags match the ones you give, read with the same public SoundCloud
API the rest of the tool uses. They then go through the usual steps: free downloads first, the
rest to Beatport and its cart, sc-likes-<first tag>-<start>-<today>.

A tag you give matches a like's genre or one of its tags when, ignoring case, accents, hyphens and #:
  - its words appear, in order, in the like's ("Drum & Bass" in "Liquid Drum and Bass");
  - &, and, n, 'n' and + all count as "and" ("Drum'n'Bass", "drum-n-bass", "Drum&Bass");
  - its letters run together are the like's ("drumandbass");
  - an abbreviation stands for the words it shortens, either way round ("DnB" or "D&B" and
    "Drum & Bass", "EDM" and "Electronic Dance Music"), where an n only ever stands for "and",
    so "Deep Night Beats" is not DnB;
  - a long name is one letter off ("Drum and Base").
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, tzinfo
from typing import Callable, Iterable, Iterator, Optional

from rapidfuzz import fuzz

from .matching import _split_dash, classify_version, fold, is_mix_upload
from .models import Episode, TrackEntry
from .textmatch import norm_dashes


@dataclass
class Likes:
    """What --sc-likes asks for: whose likes, from when to when, and which genres (none: all)."""

    user_url: str  # https://soundcloud.com/<name>
    since: date
    until: date
    tags: list[str] = field(default_factory=list)
    user_id: int = 0  # filled in once SoundCloud has looked the profile up
    username: str = ""

    @property
    def label(self) -> str:
        return f"SoundCloud likes {self.since.isoformat()} to {self.until.isoformat()}"

    @property
    def cart_name(self) -> str:
        return cart_name(self.tags, self.since, self.until)

    @property
    def request(self) -> str:
        """The run as asked for, for the report."""
        what = f"tags: {', '.join(self.tags)}" if self.tags else "every genre"
        return (f"SoundCloud likes of {self.username or self.user_url} from {self.since.isoformat()} "
                f"to {self.until.isoformat()}, {what}")


# -- the tags you give and the ones SoundCloud has ---------------------------------------------


def parse_tags(values: Optional[Iterable[str]]) -> list[str]:
    """--tags values: comma-separated, in brackets or not, given once or several times. A tag
    given twice (ignoring case) is kept once, as first written."""
    out: list[str] = []
    seen: set[str] = set()
    for v in values or []:
        for part in (v or "").strip().strip("[]").split(","):
            tag = part.strip().strip("[]\"'“”‘’").strip()
            if tag and tag.casefold() not in seen:
                seen.add(tag.casefold())
                out.append(tag)
    return out


_TAG = re.compile(r'"([^"]*)"|(\S+)')


def tag_list(text: Optional[str]) -> list[str]:
    """A SoundCloud tag_list as tags: space-separated, multi-word ones in double quotes. Machine
    tags (soundcloud:source=iphone, geo:lat=...) are left out."""
    out = []
    for quoted, bare in _TAG.findall(text or ""):
        t = (quoted or bare).strip()
        if t and "=" not in t:
            out.append(t)
    return out


# 'n', ’n’, 'n and n' as "and" (Drum'n'Bass, Rock 'n Roll, Drum n' Bass), never the 'N of O'Neil
_N_AND = re.compile(r"\s*['’‘`]n(?:['’‘`]|\b)\s*|\s+n['’‘`]\s*", re.I)


def _words(text: Optional[str]) -> list[str]:
    """A genre's words for comparing: "Drum & Bass", "drum-n-bass" and "Drum'n'Bass" all give
    ['drum', 'and', 'bass'], and "D&B", "D'n'B" and "d n b" give ['dnb']."""
    s = _N_AND.sub(" and ", text or "").replace("+", " and ")
    words = ["and" if w == "n" else w for w in fold(s).split()]
    out: list[str] = []
    i = 0
    while i < len(words):
        j = i
        if len(words[i]) == 1 and words[i].isalpha():  # single letters joined by "and": d and b -> dnb
            while (j + 2 < len(words) and words[j + 1] == "and" and len(words[j + 2]) == 1
                   and words[j + 2].isalpha()):
                j += 2
        if j > i:
            out.append("".join("n" if w == "and" else w for w in words[i:j + 1]))
        else:
            out.append(words[i])
        i = j + 1
    return out


def _within(part: list[str], whole: list[str]) -> bool:
    n = len(part)
    return any(whole[i:i + n] == part for i in range(len(whole) - n + 1))


def _abbreviation(words: list[str]) -> str:
    """The abbreviation a genre is, if it is one word of 2 to 5 letters ("dnb", "edm")."""
    return words[0] if len(words) == 1 and 2 <= len(words[0]) <= 5 and words[0].isalpha() else ""


def _initials(words: list[str]) -> str:
    """['drum', 'and', 'bass'] -> 'dnb'. A word starting with n gives 'N', which no abbreviation
    has, so an abbreviation's n only ever stands for "and"."""
    return "".join("n" if w == "and" else ("N" if w[0] == "n" else w[0]) for w in words)


def _runs(words: list[str]) -> Iterator[list[str]]:
    """Every stretch of 2 to 6 words an abbreviation could stand for."""
    for i in range(len(words)):
        for j in range(i + 2, min(len(words), i + 6) + 1):
            if words[i] != "and" and words[j - 1] != "and":
                yield words[i:j]


def matches_tag(tag: Optional[str], value: Optional[str]) -> bool:
    """Whether a like's genre or tag (`value`) is the genre `tag` names (see the module's notes)."""
    q, v = _words(tag), _words(value)
    qb, vb = [w for w in q if w != "and"], [w for w in v if w != "and"]
    if not qb or not vb:
        return False
    if _within(qb, vb):  # "Drum & Bass" in "Liquid Drum and Bass", "DnB" in "DnB/Jungle"
        return True
    if "".join(q) == "".join(v) or "".join(qb) == "".join(vb):  # "drumandbass", "drum bass"
        return True
    short = _abbreviation(q)  # "DnB" for "Drum & Bass"
    if short and any(_initials(run) == short for run in _runs(v)):
        return True
    if len(qb) >= 2 and _initials(q) in v:  # "Drum & Bass" for "DnB"
        return True
    x, y = "".join(q), "".join(v)  # one letter off in a long name: "Drum and Base"
    return min(len(x), len(y)) >= 8 and fuzz.ratio(x, y) >= 90


def genre_match(tags: list[str], track: dict) -> str:
    """Why a liked track counts for these tags ("genre: Drum & Bass", "tag: dnb"), or ""."""
    genre = (track.get("genre") or "").strip()
    values = ([("genre", genre)] if genre else []) + [("tag", t) for t in tag_list(track.get("tag_list"))]
    for kind, value in values:
        if any(matches_tag(t, value) for t in tags):
            return f"{kind}: {value}"
    return ""


# -- dates, the cart's name and whose likes -----------------------------------------------------

_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december"]


def _month(word: str) -> int:
    w = word.lower().rstrip(".")
    return next((i for i, m in enumerate(_MONTHS, 1) if w == m or (len(w) >= 3 and m.startswith(w))), 0)


def parse_day(text: Optional[str], today: date) -> date:
    """--sc-likes's start date: 2026-07-01 (or 2026/07/01), 7/1/2026 or 7/1 (month first), or
    July 1, Jul 1st 2026, 1 July 2026. Without a year, the last such day up to today."""
    s = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", (text or "").strip(), flags=re.I).replace(",", " ")
    s = re.sub(r"\s+", " ", s).strip()
    y: Optional[int] = None
    m = d = 0
    if mt := re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s):
        y, m, d = (int(x) for x in mt.groups())
    elif mt := re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?", s):
        m, d, y = int(mt.group(1)), int(mt.group(2)), int(mt.group(3)) if mt.group(3) else None
    elif mt := re.fullmatch(r"([A-Za-z]+\.?) (\d{1,2})(?: (\d{4}))?", s):
        m, d, y = _month(mt.group(1)), int(mt.group(2)), int(mt.group(3)) if mt.group(3) else None
    elif mt := re.fullmatch(r"(\d{1,2}) ([A-Za-z]+\.?)(?: (\d{4}))?", s):
        d, m, y = int(mt.group(1)), _month(mt.group(2)), int(mt.group(3)) if mt.group(3) else None
    if not m or not d:
        raise ValueError(f"can't read {text!r} as a date: give it as 2026-07-01")
    try:
        day = date(today.year if y is None else y, m, d)
        if y is None and day > today:
            day = date(today.year - 1, m, d)
    except ValueError:
        raise ValueError(f"{text!r} isn't a date: give it as 2026-07-01") from None
    if day > today:
        raise ValueError(f"{day.isoformat()} is after today ({today.isoformat()})")
    return day


def like_day(created_at: Optional[str], tz: Optional[tzinfo] = None) -> Optional[date]:
    """The day a like was made where you are (or in `tz`). SoundCloud gives the time in UTC, so
    a like at 10 PM in Chicago on June 30 is June 30, not July 1."""
    s = (created_at or "").strip()
    try:
        if re.fullmatch(r"\d{4}/\d\d/\d\d \d\d:\d\d:\d\d [+-]\d{4}", s):  # older API answers
            t = datetime.strptime(s, "%Y/%m/%d %H:%M:%S %z")
        else:
            t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(tz).date()


def cart_name(tags: list[str], since: date, until: date) -> str:
    """The run's Beatport cart: sc-likes-<first tag>-<start>-<end>, "sc-likes-DnB-2026-07-01-2026-12-11".
    The tag keeps its letters and case; & becomes "and" and anything else between words "_"."""
    s = unicodedata.normalize("NFKD", (tags[0] if tags else "all").replace("&", " and "))
    s = "".join(c for c in s if not unicodedata.combining(c))
    tag = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_") or "all"
    return f"sc-likes-{tag}-{since.isoformat()}-{until.isoformat()}"


def profile_url(text: Optional[str]) -> str:
    """https://soundcloud.com/<name> from a link to any page of a profile, or the bare name."""
    s = (text or "").strip()
    if not s:
        raise ValueError("give a SoundCloud profile link, like soundcloud.com/<you>")
    if "/" in s or "." in s:
        m = re.match(r"(?:https?://)?(?:(?:www|m)\.)?soundcloud\.com/([^/?#\s]+)", s, re.I)
        if not m:
            raise ValueError(f"{text!r} isn't a SoundCloud profile link, like soundcloud.com/<you>")
        name = m.group(1)
    else:
        name = s.lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError(f"{text!r} isn't a SoundCloud profile name")
    return f"https://soundcloud.com/{name}"


# -- a liked upload as a tracklist line -----------------------------------------------------------

# Tags in front of "Artist - Title": [FREE DL], (Premiere), PREMIERE:, Exclusive Premiere |, OUT NOW -
_LEAD = re.compile(
    r"^\s*(?:\[[^\]]*\]|\((?:free|premiere|exclusive)[^)]*\)|"
    r"(?:exclusive\s+)?(?:premiere|exclusive|free\s*(?:download|dl|d/l)|out\s*now)\s*[:|-])\s*", re.I)
# Brackets that say what the upload is, not which recording: (Clip), [OUT NOW], (Free Download)
_PREVIEW = re.compile(
    r"\s*[(\[]\s*(?:clip|preview|snippet|teaser|sample|short|premiere|exclusive|out\s+(?:now|soon)\b[^)\]]*|"
    r"forthcoming\b[^)\]]*|free\s*(?:download|dl|d/l)\b[^)\]]*)\s*[)\]]", re.I)
_PREVIEW_TAIL = re.compile(r"\s+[-|]\s*(?:clip|preview|snippet|teaser)\s*$", re.I)
_SQUARE = re.compile(r"\s*\[([^\[\]]*)\]")
_ROUND = re.compile(r"\s*\(([^()]*)\)")
# Words that name a release, not a recording: (Annual 2027 Sampler 2), (Future Fire Vol.10), (X EP)
_RELEASE = re.compile(r"\b(?:sampler|vol|volume|ep|lp|album|compilation)\b", re.I)
_QUOTED = re.compile(r"^(.+?)\s+[\"“'‘]([^\"“”'‘’]{2,})[\"”'’](.*)$")  # Sub Focus 'Siren'
_UPLOADER_TAIL = re.compile(r"\s*\b(?:official|music)\s*$", re.I)
_ARTIST_FEAT = re.compile(r"\s*[(\[]\s*(?:feat\b\.?|ft\b\.?|featuring\b|with\b|w/)\s*([^)\]]+)[)\]]\s*", re.I)


def _clean(title: str) -> str:
    s = _PREVIEW.sub("", title)
    s = _SQUARE.sub(lambda m: m.group(0) if classify_version(m.group(1)) else "", s)  # [VIP] stays, [Label] goes
    # A release's name goes (its numbers would make the track's title look different); a version stays
    s = _ROUND.sub(lambda m: "" if _RELEASE.search(m.group(1)) and not classify_version(m.group(1)) else m.group(0), s)
    s = _PREVIEW_TAIL.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(" -|")
    parts = re.split(r"\s+-\s+", s)
    if len(parts) > 1 and classify_version(parts[-1]):
        # "One Ft. Pharrell Williams - 5X Bootleg": the version in brackets, where a "Ft." can't take it
        s = f"{' - '.join(parts[:-1])} ({parts[-1]})"
    return s


def like_entry(track: dict, position: int, liked: date) -> TrackEntry:
    """A liked upload as a tracklist line: "Artist - Title" from its title, else the title under
    the label's listed artist or the uploader's name. Premiere, clip and free-download tags are
    left out, since Beatport's names don't have them. The day it was liked goes in the report's
    Time column."""
    raw = track.get("title") or ""
    s = norm_dashes(raw).strip()
    while _LEAD.match(s):
        rest = _LEAD.sub("", s, count=1)
        if rest.startswith("- "):  # "[IVY] - Vertigo": the brackets are the artist's name
            break
        s = rest
    parts = _split_dash(s)
    quoted = None if parts else _QUOTED.match(s)
    if parts:
        artist, title = parts
    elif quoted:
        artist, title = quoted.group(1), quoted.group(2) + quoted.group(3)
    else:
        meta = ((track.get("publisher_metadata") or {}).get("artist") or "").strip()
        uploader = ((track.get("user") or {}).get("username") or "").strip()
        artist, title = meta or _UPLOADER_TAIL.sub("", uploader).strip() or uploader, s
    title = _clean(title) or title.strip()
    feat = _ARTIST_FEAT.search(artist)
    if feat and artist[:feat.start()].strip():  # "Odd Mob (feat. Lizzy Land)": the featured artist goes with the title
        artist = f"{artist[:feat.start()]} {artist[feat.end():]}"
        title = f"{title} (feat. {feat.group(1).strip()})"
    return TrackEntry(position=position, artist=re.sub(r"\s+", " ", artist).strip(), title=title, raw=raw,
                      source="soundcloud likes", timestamp=liked.isoformat())


# -- reading them ----------------------------------------------------------------------------------


def read_likes(sc, likes: Likes, log: Callable[[str], None] = print, tz: Optional[tzinfo] = None
               ) -> tuple[Episode, list[tuple[dict, str]]]:
    """Your likes as an episode whose tracklist is the liked tracks that count, newest first, plus
    each one's upload and why it counts (in the same order). Mixes (uploads over 20 minutes) are
    left out, and the notes say which, and which other genres were liked in that time."""
    if not likes.user_id:
        user = sc.user(likes.user_url)
        likes.user_id, likes.username = int(user["id"]), user.get("username") or likes.username
        likes.user_url = user.get("permalink_url") or likes.user_url
    who = likes.username or likes.user_url
    span = f"{likes.since.isoformat()} to {likes.until.isoformat()}"
    log(f"Reading {who}'s SoundCloud likes from {span}"
        + (f", keeping the ones tagged {', '.join(likes.tags)}" if likes.tags else ""))
    kept: list[tuple[date, dict, str]] = []
    mixes: list[dict] = []
    others: Counter = Counter()
    spelled: dict[str, str] = {}
    read = in_range = undated = 0
    for page in sc.like_pages(likes.user_id):
        days = []
        for item in page:
            t, day = item.get("track"), like_day(item.get("created_at"), tz)
            if not isinstance(t, dict):
                continue
            if day is None:
                undated += 1
                continue
            read += 1
            days.append(day)
            if not likes.since <= day <= likes.until:
                continue
            in_range += 1
            genre = (t.get("genre") or "").strip()
            why = genre_match(likes.tags, t) if likes.tags else (f"genre: {genre}" if genre else "no genre")
            if not why:
                key = fold(genre) or "no genre"
                spelled.setdefault(key, genre or "no genre")
                others[key] += 1
            elif is_mix_upload(t):
                mixes.append(t)
            else:
                kept.append((day, t, why))
        if days:
            log(f"  {read} likes read, back to {min(days).isoformat()}")
        if days and max(days) < likes.since:
            break  # newest first, so the rest are older still
    missing = [t["id"] for _, t, _ in kept if "description" not in t and t.get("id") is not None]
    if missing:  # a short form of the track: fetch it whole, for its free-download and buy links
        try:
            full = sc.tracks(missing)
            kept = [(d, full.get(t.get("id"), t), w) for d, t, w in kept]
        except Exception as e:
            log(f"  ! couldn't read {len(missing)} liked tracks in full: {e}")

    ep = Episode(label=likes.label, soundcloud_url=f"{likes.user_url.rstrip('/')}/likes",
                 soundcloud_title=f"{who}'s likes", tracklist_source="soundcloud likes")
    uploads: list[tuple[dict, str]] = []
    for i, (day, t, why) in enumerate(kept, 1):
        ep.tracks.append(like_entry(t, i, day))
        uploads.append((t, why))
    if not read and not undated:
        ep.notes.append(f"SoundCloud lists no likes for {who}: if the profile shows some, they may be private")
    else:
        ep.notes.append(f"{in_range} likes from {span}, {len(kept)} kept")
    if undated:
        ep.notes.append(f"{undated} likes came without the day they were made, so they were left out")
    if mixes:
        names = ", ".join(t.get("title") or "?" for t in mixes[:5]) + (
            f" and {len(mixes) - 5} more" if len(mixes) > 5 else "")
        ep.notes.append(f"left out {len(mixes)} liked mix{'' if len(mixes) == 1 else 'es'} (over 20 minutes; "
                        f"--sc-link with one goes through its tracklist): {names}")
    if others:
        top = ", ".join(f"{spelled[k]} {n}" for k, n in others.most_common(12))
        ep.notes.append(f"other genres liked then: {top}"
                        + (f" and {len(others) - 12} more" if len(others) > 12 else ""))
    for note in ep.notes:
        log(f"  {note}")
    return ep, uploads
