"""Find the SoundCloud uploads behind a request (a series range, a single set or a playlist)."""
from __future__ import annotations

import re
from collections import Counter
from typing import Optional

from rapidfuzz import fuzz

from .inputs import Request
from .models import Episode
from .soundcloud import SoundCloud, clean_url, describe
from .textmatch import normalize, similarity

SHOW_MATCH = 80  # how closely "user + title" must contain the show name
SET_MATCH = 70
MIN_MIX_MS = 15 * 60 * 1000

_MARKED = re.compile(
    r"(?:#|\bep(?:isode)?\.?\s*|\bvol(?:ume)?\.?\s*|\bno\.?\s*|\bchapter\s*)0*(\d{1,4})\b",
    re.I,
)
_PART = re.compile(r"(?:\bpart\s*|\bpt\.?\s*)0*(\d{1,4})\b", re.I)
_BARE = re.compile(r"(?<![\d.:])0*(\d{1,4})(?![\d.:])")


def episode_number(title: str, show: str = "") -> Optional[int]:
    """Episode number from an upload title like "Deep Cuts #012" or "Deep Cuts Vol. 3".

    A "Part 2" number is only the episode number when the title has no other number, so
    "Viper Radio 045 (Part 2)" is episode 45 and "Deep Cuts Part 2" is episode 2.
    """
    t = title
    m = _MARKED.search(t)
    if m:
        return int(m.group(1))
    # Drop numbers that are part of the show name itself (e.g. "Monstercat 2.0").
    for n in re.findall(r"\d+", show):
        t = re.sub(rf"\b{n}\b", " ", t, count=1)
    parts = {p.start(1) for p in _PART.finditer(t)}
    found = [m for m in _BARE.finditer(t) if not (len(m.group(0)) == 4 and 1990 <= int(m.group(1)) <= 2099)]  # years
    found = [m for m in found if m.start(1) not in parts] or found
    return int(found[0].group(1)) if found else None


def show_score(show: str, t: dict) -> float:
    return fuzz.token_set_ratio(normalize(show), normalize(describe(t)))


def find_series(sc: SoundCloud, req: Request, log=print) -> list[Episode]:
    wanted = set(req.episodes)
    found: dict[int, Episode] = {}

    def consider(t: dict) -> None:
        if show_score(req.query, t) < SHOW_MATCH:
            return
        n = episode_number(t.get("title", ""), req.query)
        if n in wanted and n not in found:
            found[n] = _episode(req.query, n, t)
            found[n].show = req.query

    hits = sc.search_tracks(req.query, limit=50)
    for t in hits:
        consider(t)
    # The uploader that owns most matching hits is almost certainly the show's account:
    # walking its uploads finds every episode, not just the ones search ranks highly.
    owners = Counter(
        t["user"]["id"] for t in hits if t.get("user") and show_score(req.query, t) >= SHOW_MATCH
    )
    for user_id, _ in owners.most_common(2):
        if wanted <= set(found):
            break
        for t in sc.user_tracks(user_id):
            consider(t)
    for n in sorted(wanted - set(found)):
        for t in sc.search_tracks(f"{req.query} {n}", limit=10):
            consider(t)
            if n in found:
                break
    out = []
    for n in sorted(wanted):
        if n in found:
            out.append(found[n])
        else:
            log(f"  ! episode {n} not found on SoundCloud; will try 1001Tracklists")
            out.append(Episode(label=f"{req.query} #{n}", number=n, show=req.query))
    return out


def find_playlist(pl: dict, req: Request, log=print) -> list[Episode]:
    """The mixes in a SoundCloud playlist, each with its exact upload title.

    Without episode numbers in the request, every upload in the playlist is a mix to read,
    in playlist order. With numbers ("[Viper Radio, 1-62]"), the uploads whose titles carry
    those numbers are picked (all of them, when an episode is split into parts), or, when
    most titles have no number, the uploads at those positions in the playlist (1 = first).
    An episode number with no upload is still listed, so 1001Tracklists can be asked for it.
    """
    show = req.query or pl.get("title") or ""
    tracks = pl.get("tracks") or []
    live = [t for t in tracks if not t.get("unavailable")]
    gone = len(tracks) - len(live)
    log(f"  The playlist {pl.get('title', '')!r} has {_n(len(live), 'upload')}"
        + (f" ({gone} more SoundCloud no longer serves)" if gone else ""))
    nums = [episode_number(t.get("title", ""), show) for t in live]
    by_title = 2 * sum(n is not None for n in nums) >= len(live) > 0  # titles carry episode numbers
    if not req.episodes:
        if not by_title:
            return [_playlist_episode(t, show) for t in live]
        counts = Counter(n for n in nums if n is not None)
        return [_playlist_episode(t, show, n if counts[n] == 1 else None, n) for t, n in zip(live, nums)]
    wanted = req.episodes
    out = []
    if not by_title:
        log("  Most titles in the playlist have no episode number, so the numbers count playlist positions")
        for n in wanted:
            if 1 <= n <= len(live):
                out.append(_playlist_episode(live[n - 1], show, n))
        if wanted[-1] > len(live):
            log(f"  ! the playlist has only {_n(len(live), 'upload')}, so {_ranges([n for n in wanted if n > len(live)])} "
                f"{'is' if len([n for n in wanted if n > len(live)]) == 1 else 'are'} left out")
        return out
    for n in wanted:
        hits = [t for t, m in zip(live, nums) if m == n]
        if not hits:
            log(f"  ! no upload in the playlist is episode {n}; will try 1001Tracklists")
            out.append(Episode(label=f"{show} #{n}", number=n, show=show, notes=["not in the playlist"]))
        for i, t in enumerate(hits, 1):
            ep = _playlist_episode(t, show, n, n)
            if len(hits) > 1:
                ep.label += f" ({i}/{len(hits)})"
            out.append(ep)
    left = [t.get("title", "") for t, m in zip(live, nums) if m not in wanted]
    if left:
        log(f"  Left out {_n(len(left), 'upload')} that {'is' if len(left) == 1 else 'are'} not episode "
            f"{_ranges(wanted)}: " + "; ".join(left[:5]) + ("; ..." if len(left) > 5 else ""))
    return out


def _playlist_episode(t: dict, show: str, label_n: Optional[int] = None, number: Optional[int] = None) -> Episode:
    """An upload from a playlist: labelled "<show> #<n>" when it has a number, else by its
    exact title. `number` is the episode number its title carries, for 1001Tracklists."""
    title = t.get("title") or ""
    ep = _episode(f"{show} #{label_n}" if label_n is not None and show else title, None, t)
    ep.number, ep.show = number, show
    return ep


def _ranges(nums: list[int]) -> str:
    """[1, 2, 3, 7, 9, 10] -> "1-3, 7, 9-10" """
    parts: list[str] = []
    for n in sorted(set(nums)):
        if parts and parts[-1].split("-")[-1] == str(n - 1):
            parts[-1] = f"{parts[-1].split('-')[0]}-{n}"
        else:
            parts.append(str(n))
    return ", ".join(parts)


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def upload_title(sc: SoundCloud, url: str) -> str:
    """The title of the upload or playlist a SoundCloud link points at."""
    return sc.resolve(clean_url(url)).get("title") or url


def find_set(sc: SoundCloud, req: Request, resolved: Optional[dict] = None) -> Episode:
    if req.url:
        t = resolved or sc.resolve(clean_url(req.url))  # share links add ?si=..., utm_ tags or #t=1:23
        if t.get("kind") != "track":
            raise ValueError(f"{req.url} is a SoundCloud {t.get('kind') or 'page'}, not a single upload")
        n = req.episodes[0] if req.episodes else None  # "[Show, 19]" with --sc-link
        return _episode(req.query or t.get("title") or req.url, n, t)
    best, best_s = None, 0.0
    for t in sc.search_tracks(req.query, limit=30):
        s = similarity(req.query, describe(t))
        if (t.get("full_duration") or t.get("duration") or 0) >= MIN_MIX_MS:
            s += 5
        if s > best_s:
            best, best_s = t, s
    if best is None or best_s < SET_MATCH:
        return Episode(label=req.query, notes=["not found on SoundCloud"])
    ep = _episode(req.query, None, best)
    ep.notes.append(f"SoundCloud match score {best_s:.0f}")
    return ep


def _episode(label: str, n: Optional[int], t: dict) -> Episode:
    return Episode(
        label=f"{label} #{n}" if n is not None else label,
        number=n,
        soundcloud_url=t.get("permalink_url", ""),
        soundcloud_title=t.get("title", ""),
        description=t.get("description") or "",
    )
