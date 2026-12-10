"""Pull a numbered tracklist out of free text (a SoundCloud "Behind this track" description).

Deterministic rules:
  1. If a header line fuzzy-matches "tracklist"/"track list"/"playlist"/"tl", parsing starts
     after it.
  2. A track line is "[number|timestamp] Artist - Title". Numbered/timestamped lines are
     always accepted; un-numbered "Artist - Title" lines are only accepted after a header.
  3. "w/" lines are layers on the previous track. Lines whose title or artist is "ID" are IDs.
  4. We need at least MIN_TRACKS track lines to call it a tracklist.
  5. Cue times ("00:03:04", "[1:02:03]", "(03:04)") are taken out of the line wherever they
     sit and kept in TrackEntry.timestamp, so they never reach a title or a search.
"""
from __future__ import annotations

import re
from typing import NamedTuple

from rapidfuzz import fuzz

from .models import TrackEntry
from .textmatch import norm_dashes

MIN_TRACKS = 3
HEADER_WORDS = ("tracklist", "track list", "tracklisting", "playlist", "setlist", "tl")

_TS = r"\d{1,2}:\d{2}(?::\d{2})?"
_PREFIX = re.compile(
    rf"""^\s*
    (?:
        [\[\(]?(?P<ts>{_TS})[\]\)]?\s*[-.:|)]?\s*    # 00:00  [1:02:03]  (03:04) -
      | (?P<num>\d{{1,3}})\s*(?:[.)\]:\-]|\s)\s*     # 01.  1)  [01]  1 -  01
      | \[(?P<bnum>\d{{1,3}})\]\s*
      | [•*●▪►>]\s*                   # bullets
    )
    """,
    re.X,
)
# A cue time right after the track number: "1. [00:00] Artist - Title"
_TS_LEAD = re.compile(rf"^[\[\(\{{]?(?P<ts>{_TS})[\]\)\}}]?\s*[-.:|)]?\s*")
# ... at the end of the line: "Artist - Title 00:03:04", "Title - 03:04", "Title | 3:04"
_TS_TRAIL = re.compile(rf"\s*(?:[-|@~]\s*)?[\[\(\{{]?(?P<ts>{_TS})[\]\)\}}]?\s*$")
# ... or in brackets anywhere: "Artist - Title [03:04] [LABEL]"
_TS_WRAPPED = re.compile(rf"\s*[\[\(\{{]\s*(?P<ts>{_TS})\s*[\]\)\}}]")
_LAYER = re.compile(r"^\s*(?:\+|w/|w\\)\s*", re.I)
_SEP = re.compile(r"\s+-\s+|\s*-\s+|\s+-\s*")
_ID = re.compile(r"^(?:i\.?d\.?|\?+|tba|unknown|unreleased i\.?d\.?)$", re.I)  # ID, i.d, I.D.
_URL = re.compile(r"https?://\S+")
_TRAILING_LABEL = re.compile(r"\s*\[[^\]]*\]\s*$")  # "Title [LABEL]"
_EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿️]")


def _is_header(line: str) -> bool:
    s = re.sub(r"[^a-z ]", " ", line.lower()).strip()
    if not s or len(s) > 40:
        return False
    for w in HEADER_WORDS:
        if s == w or s.startswith(w + " ") or s.endswith(" " + w):
            return True
        if len(w) > 3 and fuzz.ratio(s.split(" ")[0], w) >= 85:
            return True
    return False


def is_id_text(s: str) -> bool:
    s = s.strip().strip("\"'").strip()
    s = re.sub(r"[\(\[].*?[\)\]]", "", s).strip()  # "ID (ID Remix)" -> "ID"
    return bool(_ID.match(s)) or s == ""


def split_artist_title(text: str) -> tuple[str, str] | None:
    text = norm_dashes(text)
    parts = _SEP.split(text, maxsplit=1)
    if len(parts) != 2:
        return None
    artist, title = parts[0].strip(" \"'"), parts[1].strip(" \"'")
    if not artist or not title:
        return None
    title = _TRAILING_LABEL.sub("", title).strip()
    return artist, title


class ParsedLine(NamedTuple):
    artist: str
    title: str
    numbered: bool
    layer: bool
    timestamp: str = ""


def _usable(s: str) -> bool:
    return bool(s) and (_is_id_line(s) or split_artist_title(s) is not None)


def strip_timestamps(s: str) -> tuple[str, str]:
    """Take cue times out of a track line. Returns (line without them, first cue time).

    A trailing or bracketed time is only removed when what is left still reads as
    "Artist - Title", so a track that is really called "03:00" keeps its name.
    """
    ts = ""
    m = _TS_LEAD.match(s)
    if m and _usable(s[m.end():].strip()):
        ts, s = m.group("ts"), s[m.end():].strip()
    while True:
        m = _TS_WRAPPED.search(s)
        if not m:
            break
        rest = (s[: m.start()] + s[m.end():]).strip()
        if not _usable(rest):
            break
        ts, s = ts or m.group("ts"), rest
    m = _TS_TRAIL.search(s)
    if m and m.start() > 0:
        rest = s[: m.start()].strip()
        if _usable(rest):
            ts, s = ts or m.group("ts"), rest
    return s, ts


def parse_line(line: str, numbers: bool = True) -> ParsedLine | None:
    """numbers=False: a leading number followed only by a space ("4 Strings - Day Time") is
    part of the artist, not a track number."""
    s = _URL.sub("", _EMOJI.sub("", line)).strip()
    if not s:
        return None
    numbered = False
    ts = ""
    m = _PREFIX.match(s)
    if m and m.group("num") and not numbers and not s[m.end("num"):m.end()].strip():
        m = None
    if m and m.end() > 0 and (m.group("num") or m.group("ts") or m.group("bnum")):
        numbered = True
        ts = m.group("ts") or ""
        s = s[m.end():].strip()
    elif m and m.end() > 0:
        s = s[m.end():].strip()
    layer = False
    lm = _LAYER.match(s)
    if lm:
        layer = True
        s = s[lm.end():].strip()
    s, ts2 = strip_timestamps(s)
    ts = ts or ts2
    if _is_id_line(s):
        return ParsedLine("ID", "ID", numbered, layer, ts)
    at = split_artist_title(s)
    if not at:
        return None
    return ParsedLine(at[0], at[1], numbered, layer, ts)


def _is_id_line(s: str) -> bool:
    return bool(re.fullmatch(r"(?i)\s*i\.?d\.?\s*(?:-\s*i\.?d\.?\s*)?", norm_dashes(s)))


def parse_tracklist(text: str, source: str = "soundcloud") -> list[TrackEntry]:
    if not text:
        return []
    lines = text.replace("\r", "").split("\n")
    header_idx = next((i for i, l in enumerate(lines) if _is_header(l)), None)
    start = header_idx + 1 if header_idx is not None else 0
    entries = _entries(lines[start:], source, listed=header_idx is not None)
    return entries if len(entries) >= MIN_TRACKS else []


def parse_setlist(text: str) -> tuple[list[TrackEntry], list[str]]:
    """A tracklist the user gave (--setlist): every line that reads as "Artist - Title" is a
    track, numbered or not, and one track is enough. Anything above a "Tracklist" header is
    ignored. Returns the tracks and the lines that weren't tracks, so they can be fixed.
    """
    lines = text.replace("\r", "").split("\n")
    header = next((i for i, l in enumerate(lines) if _is_header(l) and parse_line(l) is None), -1)
    body = [l for l in lines[header + 1:] if l.strip()]
    parsed = [p for p in map(parse_line, body) if p]
    # Only a mostly numbered list has track numbers; otherwise "4 Strings - ..." keeps its 4.
    numbers = 2 * sum(p.numbered for p in parsed) > len(parsed)
    entries = _entries(body, "setlist", listed=True, numbers=numbers)
    return entries, [l.strip() for l in body if parse_line(l, numbers) is None]


# Show notes (a podcast episode's description) list tracks between prose and segment headings.
_INVISIBLE = dict.fromkeys(map(ord, "\u2060\u200b\u200c\u200d\ufeff\u00ad"), None)  # word joiners in "1. Artist"
_QUOTES = "'\"‘’“”"
_LEAD_QUOTED = re.compile(rf"^[\s.,:;\-–]*[{_QUOTES}][^{_QUOTES}]{{1,40}}[{_QUOTES}]\s*[:\-–]?\s*")  # "‘Future Fire’ Artist"
_SEGMENTS = {"in the mix", "guest mix", "mix", "intro", "outro", "interview", "future fire", "futures fire"}
_PROSE_WORDS = 18  # a line longer than this is a sentence, not "Artist - Title"


def parse_notes(text: str, show: str = "", source: str = "podcast") -> list[TrackEntry]:
    """Tracks from a show's own episode notes, where they are often listed without numbers
    and without a "Tracklist" header, between paragraphs and segment headings. Every line
    that reads as "Artist - Title" counts, except the lines that carry the show's name (the
    episode title, the intro), headings ("'In The Mix': Mollie Collins", "Future Fire:"),
    segment names ("MXTR - In The Mix") and sentences. A line that starts with "(" finishes
    the line above it ("(Modest Intentions Remix)" on a line of its own)."""
    from .textmatch import has_name, normalize

    lines: list[str] = []
    for raw in (text or "").translate(_INVISIBLE).replace("\u00a0", " ").replace("\r", "").split("\n"):
        line = re.sub(r"^\s*[>»]+\s*", "", raw).strip()  # ">> Artist - Title"
        if not line or line.strip("-–— ") == "":
            continue
        if line.startswith("(") and lines:
            lines[-1] += " " + line
            continue
        lines += _run_on(line)
    kept = [
        l for l in lines
        if not (l[0] in _QUOTES or l.endswith(":") or len(l.split()) > _PROSE_WORDS or (show and has_name(l, show)))
    ]
    entries = []
    for e in _entries(_counted(kept), source, listed=True, numbers=False):
        e.artist = _LEAD_QUOTED.sub("", e.artist).strip()
        if not e.artist or normalize(e.artist) in _SEGMENTS or normalize(e.title) in _SEGMENTS:
            continue
        if len(e.artist.split()) > 10:  # "60mins of the freshest Drum & Bass ... - hosted by X"
            continue
        e.position = len([x for x in entries if not x.is_layer]) + (0 if e.is_layer else 1)
        entries.append(e)
    return entries if len(entries) >= MIN_TRACKS else []


_BARE_NUM = re.compile(r"^(\d{1,3})\s+(?=\S)")


def _counted(lines: list[str]) -> list[str]:
    """Mark a bare leading number ("1 Artist - Title") as a track number ("1. Artist - Title")
    when the numbered line before or after it counts on from it, so "4 Strings - Day Time" in
    an unnumbered list keeps its 4."""
    nums = [(i, int(m.group(1))) for i, l in enumerate(lines) if (m := _BARE_NUM.match(l))]
    out = list(lines)
    for k, (i, n) in enumerate(nums):
        before = nums[k - 1][1] if k else None
        after = nums[k + 1][1] if k + 1 < len(nums) else None
        if before == n - 1 or after == n + 1:
            out[i] = _BARE_NUM.sub(lambda m: m.group(1) + ". ", lines[i], count=1)
    return out


def _run_on(line: str) -> list[str]:
    """"19. A - B 20. C - D" (two numbered tracks on one line) -> ["19. A - B", "20. C - D"]."""
    m = re.match(r"\s*(\d{1,3})\.\s", line)
    if not m:
        return [line]
    nxt = re.search(rf"\s(?={int(m.group(1)) + 1}\.\s)", line[m.end():])
    if not nxt:
        return [line]
    cut = m.end() + nxt.start()
    return [line[:cut].strip()] + _run_on(line[cut:].strip())


def _entries(lines: list[str], source: str, listed: bool, numbers: bool = True) -> list[TrackEntry]:
    """Tracklist lines -> entries. listed: the lines are known to be a tracklist (they follow a
    header, or the user gave them), so un-numbered "Artist - Title" lines count too."""
    entries: list[TrackEntry] = []
    misses = 0
    for line in lines:
        if not line.strip():
            continue
        parsed = parse_line(line, numbers)
        if parsed is None:
            if entries:
                misses += 1
                if misses >= 3 and not listed:
                    break
            continue
        artist, title, numbered, layer, ts = parsed
        if not numbered and not layer and not listed:
            continue
        misses = 0
        is_id = is_id_text(title) or (is_id_text(artist) and is_id_text(title))
        entries.append(
            TrackEntry(
                position=len([e for e in entries if not e.is_layer]) + (0 if layer else 1),
                artist=artist,
                title=title,
                raw=line.strip(),
                is_id=is_id,
                is_layer=layer,
                source=source,
                timestamp=ts,
            )
        )
    return entries


def id_ratio(entries: list[TrackEntry]) -> float:
    main = [e for e in entries if not e.is_layer]
    if not main:
        return 1.0
    return sum(e.is_id for e in main) / len(main)
