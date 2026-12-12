"""The end-to-end run: request -> episodes -> tracklists -> free downloads -> Beatport."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .beatport import CART_NAME_MAX, Beatport, cart_name_for, episode_cart_name
from .episodes import find_playlist, find_series, find_set
from .feeds import Podcasts
from .freedl import beatport_link, find_free_download
from .http import Blocked, Http
from .inputs import Request
from .likes import read_likes
from .matching import (MAX_RESULTS, is_bootleg, is_mix_upload, parse_spec, rank, search_queries,
                       soundcloud_candidates)
from .models import BeatportMatch, CuratedTrack, Episode, TrackEntry
from .progress import Progress
from .soundcloud import SoundCloud, clean_url
from .textmatch import normalize, similarity
from .tracklist_parser import id_ratio, parse_tracklist
from .tracklists1001 import NotCached, Tracklists1001

ID_THRESHOLD = 0.5  # more IDs than this on SoundCloud -> also ask 1001Tracklists


@dataclass
class Options:
    out_dir: Path
    download: bool = True
    beatport: bool = True
    use_1001: bool = True
    browser: bool = False  # allow a real browser window for bot checks
    include_layers: bool = True
    use_feed: bool = True  # read the show's podcast feed for tracklists SoundCloud lacks
    feed_url: str = ""  # that feed's address, instead of looking it up by the show's name


@dataclass
class RunResult:
    episodes: list[Episode] = field(default_factory=list)
    tracks: list[CuratedTrack] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)  # what was asked for, as typed
    cart_name: str = ""  # the Beatport cart this run's matches go in
    per_episode: bool = False  # one cart per episode instead (named after the show and episode number)


def episode_carts(result: RunResult, cart_name: str = "") -> dict[str, str]:
    """Each episode's own cart name, by episode label: the show and episode number
    ("viper_radio_007"), with `cart_name` in place of the show when given. Both parts of a
    two-part episode share a cart; an episode without a number is named after itself. Names
    stay short enough for Beatport's cart lists to show them whole, and never repeat."""
    names: dict[str, str] = {}
    by_key: dict[tuple, str] = {}
    for ep in result.episodes:
        if ep.number is not None:
            key: tuple = (normalize(ep.show), ep.number)
            show = ep.show or re.sub(r"\s*#\d+.*$", "", ep.label)
        else:
            key, show = (ep.label, None), ep.label
        if key not in by_key:
            name = episode_cart_name(cart_name or cart_name_for([show]), ep.number, ep.label)
            by_key[key] = _unique(name, set(by_key.values()))
        names[ep.label] = by_key[key]
    return names


def _unique(name: str, taken: set[str]) -> str:
    out, k = name, 2
    while out in taken:
        tail = f"_{k}"
        out = name[: CART_NAME_MAX - len(tail)].rstrip("_") + tail
        k += 1
    return out


def cart_groups(result: RunResult, cart_name: str, per_episode: bool = False,
                only: Optional[set[int]] = None) -> list[tuple[str, list[BeatportMatch]]]:
    """The carts to fill and the Beatport tracks for each, in run order. Every Beatport track
    goes in once, even when several tracklist lines (spelled differently) matched it: with
    per_episode, in the cart of the first episode that plays it (see episode_carts)."""
    names = episode_carts(result, cart_name) if per_episode else {}
    carts: dict[str, list[BeatportMatch]] = {}
    seen: set[int] = set()
    for t in result.tracks:
        m = t.beatport
        if not m or m.track_id in seen or (only is not None and m.track_id not in only):
            continue
        seen.add(m.track_id)
        name = cart_name
        if per_episode:
            name = names.get(t.episode) or episode_cart_name(cart_name or cart_name_for([t.episode]), None, t.episode)
        carts.setdefault(name, []).append(m)
    return list(carts.items())


def share_cart_state(result: RunResult, groups: list[tuple[str, list[BeatportMatch]]]) -> None:
    """After filling: a track that matched the same Beatport track as an earlier one is in
    whatever cart that one went in."""
    done = {m.track_id: m for _, ms in groups for m in ms}
    for t in result.tracks:
        m = t.beatport
        d = done.get(m.track_id) if m else None
        if d is not None and d is not m:
            m.in_cart, m.cart, m.cart_error = d.in_cart, d.cart, d.cart_error


def merge_tracklists(sc: list[TrackEntry], tl: list[TrackEntry]) -> list[TrackEntry]:
    """Use whichever list has fewer IDs as the base and add anything only the other knows."""
    if not sc:
        return tl
    if not tl:
        return sc
    base, other = (tl, sc) if id_ratio(tl) <= id_ratio(sc) else (sc, tl)
    merged = list(base)
    for e in other:
        if e.is_id:
            continue
        if not any(similarity(e.display, b.display) >= 85 for b in merged if not b.is_id):
            merged.append(e)
    return merged


def entry_key(e: TrackEntry) -> str:
    return normalize(e.display)


def _upload_name(t: dict) -> str:
    """A SoundCloud upload as "uploader: title"."""
    return f"{(t.get('user') or {}).get('username', '')}: {t.get('title', '')}"


class Curator:
    def __init__(self, opts: Options, http: Optional[Http] = None, log: Callable[[str], None] = print):
        self.opts = opts
        self.http = http or Http()
        self.log = log
        self.sc = SoundCloud(self.http)
        # One browser window for every site (--browser): its profile, which keeps your
        # Beatport login, can only be open once, and opening it once saves time.
        self._browser = None
        self._browser_error: Optional[Exception] = None
        window = self.browser_window if opts.browser else None
        self.tl = Tracklists1001(self.http, browser_factory=window)
        self.bp = Beatport(self.http, browser_factory=window)
        self.feeds = Podcasts(self.http, url=opts.feed_url, log=self.log) if opts.use_feed else None
        # Tracks known by their own SoundCloud upload (your likes), by (episode label, position):
        # the upload, and why it is in the run.
        self._uploads: dict[tuple[str, int], tuple[dict, str]] = {}

    def browser_window(self):
        """The run's browser window, opened the first time a site needs it."""
        if self._browser is None:
            if self._browser_error is not None:  # don't try to open it again for every page
                raise RuntimeError(f"the browser window didn't open: {self._browser_error}")
            from .browser import Browser

            try:
                self._browser = Browser()
            except Exception as e:
                self._browser_error = e
                raise
        return self._browser

    def close(self) -> None:
        """Close the browser window, if a site needed one."""
        b, self._browser = self._browser, None
        if b is not None:
            b.close()

    # -- step 1+2: episodes and their tracklists -----------------------------------
    def episodes(self, req: Request) -> list[Episode]:
        if req.likes:  # your SoundCloud likes: the liked tracks are the tracklist
            ep, uploads = read_likes(self.sc, req.likes, log=self.log)
            for e, upload in zip(ep.tracks, uploads):
                self._uploads[(ep.label, e.position)] = upload
            return [ep]
        if req.url:
            found = self.sc.resolve(clean_url(req.url))  # without ?si=..., utm_ tags, #t=1:23
            if found.get("kind") == "playlist":
                self.log(f"Reading the SoundCloud playlist at {req.url}")
                return find_playlist(self.sc.playlist(req.url, found), req, log=self.log)
            self.log(f"Using the SoundCloud upload at {req.url}")
            ep = find_set(self.sc, req, found)
            ep.tracklist_url_1001 = req.url_1001 or ""
            return [ep]
        if req.setlist:  # the user gave the tracklist, so there is no set to find
            n = req.episodes[0] if req.episodes else None
            return [Episode(label=f"{req.query} #{n}" if n is not None else req.query, number=n)]
        if req.url_1001:
            return [Episode(label=req.url_1001, tracklist_url_1001=req.url_1001)]
        if req.is_series:
            self.log(f"Finding {req.query} episodes {req.episodes[0]}-{req.episodes[-1]} on SoundCloud")
            return find_series(self.sc, req, log=self.log)
        self.log(f"Finding {req.query} on SoundCloud")
        return [find_set(self.sc, req)]

    def upload_note(self, label: str, position: int) -> str:
        """Why a track known by its upload (a like) is in the run, e.g. "genre: Drum & Bass"."""
        known = self._uploads.get((label, position))
        return known[1] if known else ""

    def fill_tracklist(self, ep: Episode, req: Request) -> None:
        if req.likes:  # read with the episode
            return
        if req.setlist:  # the user's own list: nothing to read or look up
            ep.tracks, ep.tracklist_source = list(req.setlist), "setlist"
            self.log(f"  {ep.label}: {len(ep.tracks)} track{'' if len(ep.tracks) == 1 else 's'} from your setlist")
            return
        sc_tracks = parse_tracklist(ep.description) if ep.description else []
        tracks, used = sc_tracks, ["soundcloud"] if sc_tracks else []
        has_feed = bool(self.feeds and ep.show and ep.number is not None)  # an episode of a show
        if has_feed and (not tracks or id_ratio(tracks) > ID_THRESHOLD):
            # The show's own episode notes, from its podcast feed
            reason = "no tracklist on SoundCloud" if not tracks else f"{id_ratio(tracks):.0%} IDs on SoundCloud"
            pod = self.feeds.episode(ep.show, ep.number, title=ep.soundcloud_title)
            if pod.tracks:
                tracks = merge_tracklists(tracks, pod.tracks)
                used.append("podcast")
                ep.podcast_title = pod.title
                if pod.number is not None:
                    ep.notes.append(f"the podcast feed numbers this episode {pod.number}; matched by its title")
                self.log(f"  podcast feed ({reason}): {len(pod.tracks)} tracks from {pod.title!r}"
                         + (f" (numbered {pod.number} in the feed)" if pod.number is not None else ""))
            elif pod.title:
                self.log(f"  podcast feed: {pod.title!r} lists no tracks")
        ratio = id_ratio(tracks)
        tl_tracks: list[TrackEntry] = []
        need_1001 = not tracks or ratio > ID_THRESHOLD or bool(ep.tracklist_url_1001)
        # The podcast's list is enough, but a 1001Tracklists page an earlier run fetched can
        # still add tracks the notes leave out, at no cost: read it from the cache only.
        cached_only = not need_1001 and "podcast" in used
        if (need_1001 or cached_only) and self.opts.use_1001:
            if cached_only:
                reason = "fetched earlier, adding to the podcast's list"
            elif tracks:
                reason = f"{ratio:.0%} IDs in {' + '.join(used)}"
            else:
                reason = "no tracklist on SoundCloud" + (" or in the podcast feed" if has_feed else "")
            try:
                url = ep.tracklist_url_1001 or self.tl.search(
                    ep.soundcloud_title or ep.podcast_title or req.query, ep.number, show=ep.show, offline=cached_only
                )
                if url:
                    if not cached_only:
                        ep.tracklist_url_1001 = url  # linked in the report, even if the page won't load
                    tl_tracks = self.tl.tracklist(url, offline=cached_only)
                    ep.tracklist_url_1001 = url
                    self.log(f"  1001Tracklists ({reason}): {len(tl_tracks)} tracks from {url}")
                elif not cached_only:
                    ep.notes.append("no 1001Tracklists page found")
            except NotCached:
                pass  # no earlier run fetched it: the podcast's list stands
            except Blocked as e:
                ep.notes.append(f"1001Tracklists blocked the request ({e})" + ("" if self.opts.browser else "; rerun with --browser"))
                self.log(f"  ! {ep.notes[-1]}")
            except Exception as e:
                ep.notes.append(f"1001Tracklists error: {e}")
                self.log(f"  ! {ep.notes[-1]}")
        ep.tracks = merge_tracklists(tracks, tl_tracks)
        if tl_tracks:
            used.append("1001tracklists")
        ep.tracklist_source = " + ".join(used) or "none"
        ids = sum(t.is_id for t in ep.tracks)
        self.log(f"  {ep.label}: {len(ep.tracks)} tracks ({ids} IDs) from {ep.tracklist_source}")

    # -- step 3+4: per-track work --------------------------------------------------
    def curate(self, entry: TrackEntry, episode: Episode) -> CuratedTrack:
        ct = CuratedTrack(entry=entry, episode=episode.label)
        if entry.is_id:
            ct.status = "id"
            return ct
        liked, why = self._uploads.get((episode.label, entry.position)) or (None, "")
        if liked is not None:  # a like: its own upload, unless a free copy of it is up elsewhere
            ct.notes.append(why)
            sc_track = liked
            if not find_free_download(liked):
                free = self._find_on_soundcloud(entry, ct, exclude=liked.get("permalink_url", ""), free_only=True)
                if free:
                    sc_track = free
                    ct.notes.append(f"free from another upload: {_upload_name(free)}")
        else:
            sc_track = self._find_on_soundcloud(entry, ct, exclude=episode.soundcloud_url)
        bp_hint = None
        if sc_track:
            shown = liked or sc_track  # a like links the upload you liked
            ct.soundcloud_url = shown.get("permalink_url", "")
            ct.soundcloud_title = _upload_name(shown)
            fd = find_free_download(sc_track)
            bp_hint = beatport_link(sc_track) or (beatport_link(liked) if liked else None)
            if fd:
                ct.free_download = fd
                ct.status = "gate" if fd.kind == "gate" else "free"
                if self.opts.download and fd.kind in ("soundcloud", "direct"):
                    self._download(ct, sc_track)
                if ct.status in ("downloaded", "gate"):
                    return ct
        if self.opts.beatport and is_bootleg(entry.artist, entry.title):
            ct.notes.append("a bootleg: only ever a free download, so not looked for on Beatport")
        elif self.opts.beatport:
            try:
                ct.beatport, why = self.bp.match(entry, bp_hint)
                if why:
                    ct.notes.append(why)
            except Exception as e:
                ct.notes.append(f"Beatport search failed: {e}")
            if ct.beatport:
                ct.status = "beatport"
                return ct
        ct.status = "free" if ct.free_download else "not_found"
        return ct

    def _find_on_soundcloud(self, e: TrackEntry, ct: CuratedTrack, exclude: str = "",
                            free_only: bool = False) -> Optional[dict]:
        """The SoundCloud upload of exactly this track, preferring one that is a free download
        (with free_only, only one that is)."""
        spec = parse_spec(e.artist, e.title)
        for q in search_queries(spec, "soundcloud"):
            try:
                hits = self.sc.search_tracks(q, limit=MAX_RESULTS)
            except Exception as ex:
                self.log(f"  ! SoundCloud search failed for {e.display}: {ex}")
                return None
            cands = [
                c
                for i, t in enumerate(hits[:MAX_RESULTS])
                if t.get("permalink_url") != exclude and not is_mix_upload(t)
                for c in soundcloud_candidates(t, i)
            ]
            accepted, _ = rank(spec, cands)
            free = [cv for cv in accepted if find_free_download(cv[0].raw)]
            if free_only and not free:
                continue
            if accepted:
                c, v = (free or accepted)[0]
                ct.soundcloud_score = round(v.score, 1)
                return c.raw
        return None

    def _download(self, ct: CuratedTrack, sc_track: dict) -> None:
        fd = ct.free_download
        assert fd
        url = self.sc.download_url(sc_track) if fd.kind == "soundcloud" else fd.url
        if not url:
            fd.error = "download link unavailable"
            return
        try:
            path = self.http.download(url, self.opts.out_dir / "downloads", ct.entry.display)
            fd.local_path = str(path)
            ct.status = "downloaded"
        except Exception as e:
            fd.error = str(e)[:200]
            self.log(f"  ! download failed for {ct.entry.display}: {fd.error}")

    # -- everything ----------------------------------------------------------------
    def run(self, requests: list[Request], raw: Optional[list[str]] = None, cart_name: str = "") -> RunResult:
        try:
            return self._run(requests, raw, cart_name)
        finally:
            self.close()  # the browser window, if a site needed one

    def _run(self, requests: list[Request], raw: Optional[list[str]], cart_name: str) -> RunResult:
        result = RunResult(requests=list(raw or []), cart_name=cart_name)
        for req in requests:
            for ep in self.episodes(req):
                self.fill_tracklist(ep, req)
                result.episodes.append(ep)
        seen: dict[str, CuratedTrack] = {}
        todo = [(ep, e) for ep in result.episodes for e in ep.tracks if self.opts.include_layers or not e.is_layer]
        self.log(f"Checking {len(todo)} tracklist entries for free downloads and Beatport matches")
        progress = Progress(len(todo), log=self.log)
        for ep, e in todo:
            k = entry_key(e)
            if not e.is_id and k in seen:
                seen[k].notes.append(f"also in {ep.label}")
                progress.step("duplicate", e.display)
                continue
            ct = self.curate(e, ep)
            result.tracks.append(ct)
            if not e.is_id:
                seen[k] = ct
            progress.step(ct.status, e.display)
        return result
