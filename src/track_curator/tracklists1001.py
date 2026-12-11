"""1001Tracklists: find a mix's tracklist page and read its tracks.

1001Tracklists runs bot protection. Plain HTTP is tried first; once the site serves a
check or refuses (401/403/429), a real browser window (Playwright, --browser) fetches the
pages instead, and what it fetched is cached. If search can't find the set, pass its URL
directly (see README).
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse

from bs4 import BeautifulSoup

from .http import Blocked, Http, status_of
from .models import TrackEntry
from .textmatch import has_name, similarity  # has_name: also imported from here
from .tracklist_parser import is_id_text, parse_tracklist, split_artist_title, strip_timestamps

BASE = "https://www.1001tracklists.com"
WEB_SEARCH = "https://html.duckduckgo.com/html/"
MATCH = 65


REFUSED = (401, 403, 429)  # statuses 1001Tracklists answers scripts with once it has had enough


class NotCached(Exception):
    """offline=True, and an earlier run didn't fetch this page."""


class Tracklists1001:
    def __init__(self, http: Http, browser_factory=None):
        """`browser_factory` returns the run's browser window (the same one each call, opened
        the first time); whoever passes it closes the window."""
        self.http = http
        self._browser_factory = browser_factory
        self._refused = False  # the site refused a plain request in this run: stop sending them
        self._browser_fails = 0  # pages in a row the browser couldn't get past the check on

    def _fetch(self, url: str, data: Optional[dict] = None, offline: bool = False) -> str:
        """The page from the cache, else by plain HTTP. Raises Blocked when the site refuses,
        and NotCached when `offline` and the page isn't cached."""
        method = "POST" if data else "GET"
        hit = self.http.cached(url, data=data, method=method)
        if hit is not None:
            return hit
        if offline:
            raise NotCached(url)
        if self._refused:
            raise Blocked("1001Tracklists refused this run's requests earlier")
        try:
            return self.http.text(url, data=data, method=method)
        except Blocked:
            self._refused = True
            raise
        except Exception as e:
            if status_of(e) in REFUSED:  # "401 Unauthorized" / "403 Forbidden", whatever the page says
                self._refused = True
                raise Blocked(f"1001Tracklists answered {_first_line(e)}") from e
            raise

    def _html(self, url: str, data: Optional[dict] = None, wait: Optional[str] = None,
              patience_s: int = 180, counts: bool = True, offline: bool = False) -> str:
        """The page, in a real browser window when the site blocks plain requests (with
        --browser). `patience_s`: how long to wait for someone to clear a check in the window.
        `counts`: whether failing here counts toward giving up on the browser."""
        try:
            return self._fetch(url, data, offline)
        except Blocked:
            if not self._browser_factory or self._browser_fails >= 2:
                raise  # no browser, or it failed on the last two pages: don't wait minutes on each
        try:
            # browser path: the site's GET search page stands in for the search form
            html = self._browser_factory().html(f"{BASE}/search/result.php?" + urlencode(data) if data else url,
                                                wait_selector=wait, human_timeout_s=patience_s)
        except Exception as e:
            self._browser_fails += counts
            raise Blocked(f"the browser window didn't get past 1001Tracklists' check either ({_first_line(e)})") from e
        self._browser_fails = 0
        self.http.remember(url, html, data=data, method="POST" if data else "GET")  # later runs skip the browser
        return html

    # -- search -----------------------------------------------------------------
    def search(self, query: str, episode: Optional[int] = None, show: str = "", offline: bool = False) -> Optional[str]:
        """Best-matching tracklist URL for a set name, or None.

        `show` is the series the set belongs to ("Viper Radio"): when the set's name carries it,
        a page must carry it too, so another show's episode with the same number never wins.
        The site's search is asked first, then again for "<show> <number>", then the web.
        `offline`: only searches an earlier run made (from the cache).
        """
        queries = [query]
        if show and episode is not None:
            queries += [f"{show} {episode:03d}", f"{show} {episode}"]
        queries = list(dict.fromkeys(q.strip() for q in queries if q.strip()))
        cands: list[tuple[str, str]] = []
        for q in queries:
            cands += self._site_search(q, offline)
            pick = pick_tracklist(cands, query, episode, show)
            if pick:
                return pick
        for q in queries[:2]:
            cands += self._web_search(q, offline)
            pick = pick_tracklist(cands, query, episode, show)
            if pick:
                return pick
        if not offline and self._refused and self._browser_factory and self._browser_fails < 2:
            # Last resort: the site's search page in the browser window, without waiting long.
            try:
                html = self._html(f"{BASE}/search/result.php", data=_search_form(queries[-1]),
                                  wait="a[href*='/tracklist/']", patience_s=20, counts=False)
                cands += _tracklist_links(html, BASE)
            except Exception:
                pass
        return pick_tracklist(cands, query, episode, show)

    def _site_search(self, query: str, offline: bool = False) -> list[tuple[str, str]]:
        """Tracklist links from the site's own search, by plain HTTP only (no browser)."""
        try:
            return _tracklist_links(self._fetch(f"{BASE}/search/result.php", data=_search_form(query), offline=offline),
                                    BASE)
        except Exception:
            return []

    def _web_search(self, query: str, offline: bool = False) -> list[tuple[str, str]]:
        """Fallback: a web search restricted to 1001tracklists.com. A results page with no
        results at all (the search engine's own "unusual traffic" page reads that way) is not
        cached, so a later run asks again."""
        url, params = WEB_SEARCH, {"q": f"site:1001tracklists.com/tracklist {query}"}
        cached = self.http.cached(url, params=params)
        if cached is None and offline:
            return []
        try:
            html = cached if cached is not None else self.http.text(url, params=params, cache=False)
        except Exception:
            return []
        out = []
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select("a.result__a, a[href]"):
            href = a.get("href", "")
            if "uddg=" in href:
                href = unquote(parse_qs(urlparse(href).query).get("uddg", [""])[0])
            if "1001tracklists.com/tracklist/" in href:
                out.append((href.split("#")[0], a.get_text(" ", strip=True)))
        if cached is None and soup.select("a.result__a"):
            self.http.remember(url, html, params=params)
        return out

    # -- tracklist --------------------------------------------------------------
    def tracklist(self, url: str, offline: bool = False) -> list[TrackEntry]:
        """The tracks on a tracklist page; `offline`: only from the cache (else NotCached)."""
        html = self._html(url, wait="div.tlpItem, [itemprop='tracks']", offline=offline)
        return parse_tracklist_page(html)


def _search_form(query: str) -> dict:
    return {"main_search": query, "search_selection": "9"}


def _first_line(e: Exception) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:200]


def _tracklist_links(html: str, base: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for a in soup.select("a[href*='/tracklist/']"):
        href = urljoin(base, a["href"]).split("#")[0]
        if href in seen:
            continue
        seen.add(href)
        out.append((href, a.get_text(" ", strip=True)))
    return out


# Dates and years in a tracklist's name or address ("viper-radio-063-2026-11-13") are not
# episode numbers.
_DATE = re.compile(r"(?<!\d)(?:(?:19|20)\d\d[-./ ]\d{1,2}[-./ ]\d{1,2}|\d{1,2}[-./ ]\d{1,2}[-./ ](?:19|20)\d\d)(?!\d)")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")


def label_numbers(label: str) -> set[int]:
    """The numbers in a tracklist's name or address that could be its episode number."""
    return {int(n) for n in re.findall(r"\d+", _YEAR.sub(" ", _DATE.sub(" ", label)))}


def pick_tracklist(cands: list[tuple[str, str]], query: str, episode: Optional[int], show: str = "") -> Optional[str]:
    must = show if show and has_name(query, show) else ""
    best, best_s = None, 0.0
    for url, text in cands:
        slug = urlparse(url).path.rstrip("/").split("/")[-1].removesuffix(".html").replace("-", " ")
        label = f"{text} {slug}"
        if must and not has_name(label, must):
            continue  # another show's episode
        s = similarity(query, label)
        if episode is not None:
            s += 15 if episode in label_numbers(label) else -40
        if s > best_s:
            best, best_s = url, s
    return best if best_s >= MATCH else None


def parse_tracklist_page(html: str) -> list[TrackEntry]:
    """Read tracks from a 1001Tracklists tracklist page.

    Each row is a `div.tlpItem`; its name is in `meta[itemprop=name]` or `.trackValue`,
    and its number cell reads "w/" for a track layered over the previous one.
    """
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("div.tlpItem") or soup.select("[itemprop='tracks']")
    entries: list[TrackEntry] = []
    pos = 0
    for row in rows:
        name = ""
        meta = row.select_one("meta[itemprop='name']")
        if meta and meta.get("content"):
            name = meta["content"]
        if not name:
            tv = row.select_one(".trackValue")
            name = tv.get_text(" ", strip=True) if tv else ""
        name, ts = strip_timestamps(re.sub(r"\s+", " ", name).strip())
        if not name:
            continue
        num_el = row.select_one("[id$='_tracknumber_value'], .fontXL, .trackNumber")
        num_txt = num_el.get_text(strip=True).lower() if num_el else ""
        layer = num_txt.startswith("w/") or "tlpSubTog" in (row.get("class") or [])
        at = split_artist_title(name)
        if at:
            artist, title = at
        else:
            artist, title = ("ID", "ID") if is_id_text(name) else ("", name)
        if not layer:
            pos += 1
        entries.append(
            TrackEntry(
                position=pos,
                artist=artist,
                title=title,
                raw=name,
                is_id=is_id_text(title) or (artist.upper() == "ID" and is_id_text(title)),
                is_layer=layer,
                source="1001tracklists",
                timestamp=ts,
            )
        )
    if not entries:  # page layout changed: fall back to the text parser
        text = soup.get_text("\n")
        entries = parse_tracklist(text, source="1001tracklists")
    return entries
