"""Beatport: match tracklist entries to Beatport tracks, then fill a named cart.

Search reads the JSON that beatport.com embeds in its own search page (__NEXT_DATA__),
so no API key is needed. Each result is checked by matching.judge before it is accepted.
Adding to a cart uses a real browser window logged in as you, because Beatport has no
public cart API: the run's cart is created (or reused) on the Cart Preferences page, then
ticked in each track's cart list (the down arrow next to its buy button).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from pathlib import Path
from urllib.parse import urlencode
from typing import Any, Callable, Iterator, Optional

from bs4 import BeautifulSoup

from .http import Blocked, Http, status_of
from .matching import MAX_RESULTS, beatport_candidate, judge, parse_spec, rank, search_queries
from .models import BeatportMatch, TrackEntry
from .textmatch import slugify

WEB = "https://www.beatport.com"
CARTS_URL = f"{WEB}/account/carts"


def _walk(o: Any) -> Iterator[dict]:
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _names(lst: Any, remixers: bool) -> list[str]:
    """Artist names from a Beatport credit list, split into artists and remixers by role."""
    out: list[str] = []
    for a in lst or []:
        if not isinstance(a, dict):
            continue
        name = (a.get("artist_name") or a.get("name") or "").strip()
        is_remixer = "remixer" in (a.get("artist_type_name") or "").lower()
        if name and is_remixer == remixers and name not in out:
            out.append(name)
    return out


def _track(d: dict) -> Optional[dict]:
    tid = d.get("track_id") or (d.get("id") if "mix_name" in d else None)
    name = d.get("track_name") or d.get("name")
    if not tid or not name or "mix_name" not in d:
        return None
    price = d.get("price")
    if isinstance(price, dict):
        price = price.get("display") or price.get("value")
    release = d.get("release") if isinstance(d.get("release"), dict) else {}
    label = d.get("label") or release.get("label")  # search results | track pages
    label = label if isinstance(label, dict) else {}
    remixers = _names(d.get("artists"), remixers=True)
    for r in _names(d.get("remixers"), remixers=False):  # older pages list remixers separately
        if r not in remixers:
            remixers.append(r)
    return {
        "id": int(tid),
        "name": name,
        "mix": d.get("mix_name") or "",
        "artists": _names(d.get("artists"), remixers=False),
        "remixers": remixers,
        "label": label.get("label_name") or label.get("name") or "",
        "price": str(price or ""),
        "slug": d.get("slug") or slugify(name),
    }


def tracks_from_next_data(html: str) -> list[dict]:
    """Tracks from a beatport.com page's __NEXT_DATA__ blob, in the page's own order.

    On a search page that is the "search-tracks" query's result list; other pages fall
    back to every track-shaped object in the blob.
    """
    soup = BeautifulSoup(html, "html.parser")
    tag = soup.find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        return []
    data = json.loads(tag.string)
    queries = (((data.get("props") or {}).get("pageProps") or {}).get("dehydratedState") or {}).get("queries") or []
    for q in queries:
        key = q.get("queryKey") or []
        if key and key[0] == "search-tracks":
            items = (((q.get("state") or {}).get("data") or {}).get("data")) or []
            return [t for t in (_track(d) for d in items if isinstance(d, dict)) if t]
    out, seen = [], set()
    for d in _walk(data):
        t = _track(d)
        if t and t["id"] not in seen:
            seen.add(t["id"])
            out.append(t)
    return out


def track_url(t: dict) -> str:
    return f"{WEB}/track/{t['slug']}/{t['id']}"


REFUSED = (401, 403, 429)


class Beatport:
    def __init__(self, http: Http, browser_factory: Optional[Callable[[], Any]] = None):
        self.http = http
        self._browser_factory = browser_factory  # the run's browser window, with --browser
        self._refused = False  # Beatport turned a plain request away: use the browser from now on
        self._browser_fails = 0

    def _page(self, url: str, params: Optional[dict] = None) -> str:
        """A beatport.com page: from the cache, by plain HTTP, or, once Beatport has turned plain
        requests away (its bot check answers 403), from the browser window (--browser)."""
        if not self._refused:
            try:
                return self.http.text(url, params=params)  # the cache first, then the site
            except Exception as e:
                if not (isinstance(e, Blocked) or status_of(e) in REFUSED):
                    raise
                self._refused = True
        hit = self.http.cached(url, params=params)
        if hit is not None:
            return hit
        if not self._browser_factory:
            raise Blocked("Beatport turns this tool's searches away (a bot check); rerun with --browser")
        if self._browser_fails >= 3:
            raise Blocked("Beatport searches in the browser window failed 3 times in a row, so they stopped")
        self.http.pace(url)
        try:
            html = self._browser_factory().get(url + ("?" + urlencode(params) if params else ""),
                                               marker="__NEXT_DATA__", ready="script#__NEXT_DATA__")
        except Exception as e:
            self._browser_fails += 1
            raise Blocked(f"the browser window couldn't load Beatport ({_first_line(e)})") from e
        self._browser_fails = 0
        self.http.remember(url, html, params=params)
        return html

    def search(self, q: str) -> list[dict]:
        return tracks_from_next_data(self._page(f"{WEB}/search/tracks", {"q": q}))

    def track(self, url: str) -> Optional[dict]:
        """The track a beatport.com/track/<slug>/<id> link points at, read from its page."""
        m = re.search(r"/track/([^/?#]+)/(\d+)", url or "")
        if not m:
            return None
        tid = int(m.group(2))
        html = self._page(f"{WEB}/track/{m.group(1)}/{tid}")
        return next((t for t in tracks_from_next_data(html) if t["id"] == tid), None)

    def match(self, entry: TrackEntry, hint_url: Optional[str] = None) -> tuple[Optional[BeatportMatch], str]:
        """The Beatport track this tracklist line names, or (None, why not).

        A Beatport link on the track's SoundCloud upload is checked with the same rules as a
        search result, since descriptions also link originals and other releases.
        """
        spec = parse_spec(entry.artist, entry.title)
        hint_note = ""
        if hint_url and "/track/" in hint_url:
            try:
                t = self.track(hint_url)
            except Exception:
                t = None  # page didn't load: search instead
            if t:
                c = beatport_candidate(t)
                v = judge(spec, c)
                if v.ok:
                    return _match(t, v.score, f"linked from its SoundCloud upload · {v.reason}"), ""
                hint_note = f"; its SoundCloud upload links {c.display}, rejected because {v.reason}"
        closest = None
        tried = []
        for q in search_queries(spec, "beatport"):
            tried.append(q)
            results = self.search(q)[:MAX_RESULTS]
            accepted, near = rank(spec, [beatport_candidate(t, i) for i, t in enumerate(results)])
            if accepted:
                c, v = accepted[0]
                return _match(c.raw, v.score, v.reason, q), ""
            if near and (closest is None or (near[1].artist_hit, near[1].title_score) > (closest[1].artist_hit, closest[1].title_score)):
                closest = near
        note = f"Beatport: no match in the top {MAX_RESULTS} for " + " / ".join(f'"{q}"' for q in tried)
        if closest:
            note += f"; closest: {closest[0].display}, rejected because {closest[1].reason}"
        return None, note + hint_note


def _match(t: dict, score: float, reason: str, query: str = "") -> BeatportMatch:
    return BeatportMatch(
        track_id=t["id"], url=track_url(t), artists=", ".join(t["artists"]), name=t["name"], mix=t["mix"],
        label=t["label"], price=t["price"], score=round(score, 1), reason=reason, query=query,
    )



# -- cart ------------------------------------------------------------------------------
#
# What the cart step relies on (beatport.com, October 2026):
# - Every page's header holds a hidden list of your carts: buttons labelled
#   "Open <cart>, <n> items" around an icon with data-testid "cart-<cart>".
# - Cart Preferences (/account/carts) lists your carts and has a "New Cart" button.
# - A track page's buy button shows the price, or "In Cart" once the track is in any of your
#   carts. The down arrow beside it opens a list of your carts, each with a checkbox, and
#   ticking one adds the track to that cart. The buy button itself adds to your default
#   cart, so it is only pressed with --default-cart.

# Text of a track's buy button: its price, or "In Cart".
BUY_TEXT = r"\bin cart\b|\badd to cart\b|^buy\b|[$€£]\s?\d|\d[.,]\d\d\s?[$€£]"


MAX_FAILS_IN_ROW = 5  # this many tracks failing one after another stops the cart step
# beatport.com's cart lists never show which carts a track is in (and clicking one it is in
# takes it out), so the cart step goes by the cart data the pages load. Only the stand-in in
# tests/beatport_site, which has no such data, may be read from its checkboxes.
TRUST_BOXES = False
DATA_WAIT = 15  # seconds to wait for the first cart data after logging in


class CartPageError(RuntimeError):
    """The page's cart controls aren't where this version looks for them."""


class _StopCart(CartPageError):
    """Carrying on would put tracks in the wrong cart."""


def cart_name_for(requests: list[str], limit: int = 100) -> str:
    """The run's cart name: the request text, normalised like a Python identifier.

    "[LUMBERJVCK's Deep Cuts, 18-18]" -> "lumberjvcks_deep_cuts_18_18"
    """
    import unicodedata

    s = " ".join(requests)
    s = re.sub(r"https?://(www\.)?", "", s)
    s = unicodedata.normalize("NFKD", s.translate(str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "ß": "ss", "ł": "l"})))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"['’‘`´]", "", s)
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s[:limit].rstrip("_") or "track_curator"


CART_NAME_MAX = 20  # Beatport's cart lists cut longer names short ("lumberjvcks_deep_cut...")


def episode_cart_name(base: str, number: Optional[int], label: str = "") -> str:
    """An episode's own cart: "viper_radio" + 7 -> "viper_radio_007", short enough for Beatport's
    cart lists to show it whole, so no two episodes' carts look alike there."""
    if number is None:
        return cart_name_for([label or base], limit=CART_NAME_MAX)
    tail = f"_{number:03d}"
    return (base[: CART_NAME_MAX - len(tail)].rstrip("_") or "cart") + tail


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _first_line(e: Exception) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:200]


def _poll(page, fn: Callable[[], Any], seconds: float, step_ms: int = 250) -> Any:
    """fn() until it returns something truthy or `seconds` pass (then its last value)."""
    end = time.monotonic() + seconds
    while True:
        try:
            value = fn()
        except Exception:  # the page navigated or re-rendered mid-call
            value = None
        if value or time.monotonic() >= end:
            return value
        page.wait_for_timeout(step_ms)


def _first_visible(locators: list, timeout_ms: int = 2500):
    """The first locator (of several guesses) that shows up on the page."""
    for loc in locators:
        try:
            loc.first.wait_for(state="visible", timeout=timeout_ms)
            return loc.first
        except Exception:
            continue
    return None


# Helpers shared by the page scripts below. A cart row is the largest element around one
# checkbox that holds no other checkbox; its label is its text.
_JS_LIB = r"""
  const BOXES = 'input[type=checkbox], [role=checkbox], [role=menuitemcheckbox], [role=switch], [aria-checked]';
  const CONSENT = '#onetrust-consent-sdk, #onetrust-pc-sdk, #onetrust-banner-sdk';
  const shown = e => {
    if (!e || e.nodeType !== 1) return false;
    const r = e.getBoundingClientRect();
    if (!r.width || !r.height) return false;
    for (let x = e; x; x = x.parentElement) {
      const s = getComputedStyle(x);
      if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
    }
    return true;
  };
  const text = e => ((e && e.innerText) || '').replace(/\s+/g, ' ').trim();
  const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join('').replace(/\s+/g, ' ').trim();
  const unmark = a => document.querySelectorAll('[' + a + ']').forEach(e => e.removeAttribute(a));
  const ELL = /\s*(\.\.\.|…)$/;
  const short = r => ELL.test(r.label) ? r.label.replace(ELL, '') : null;
  const state = el => {
    for (const e of [el && (el.matches('input') ? el : el.querySelector('input[type=checkbox]')), el]) {
      if (!e) continue;
      if (e.matches('input')) return e.checked;
      const a = e.getAttribute('aria-checked'), d = e.getAttribute('data-state');
      if (a === 'true' || a === 'mixed' || d === 'checked') return true;
      if (a === 'false' || d === 'unchecked') return false;
    }
    return null;
  };
  const cartRows = () => {
    const all = [...document.querySelectorAll(BOXES)].filter(e => !e.closest(CONSENT));
    const outer = all.filter(e => !all.some(o => o !== e && o.contains(e)));
    const rows = [];
    for (const box of outer) {
      let row = box;
      for (let p = box.parentElement; p && p !== document.body; p = p.parentElement) {
        if (outer.some(o => o !== box && p.contains(o)) || text(p).length > 160) break;
        row = p;
      }
      if (!shown(row)) continue;
      const attrs = [row, ...row.querySelectorAll('*')].flatMap(e =>
        ['aria-label', 'title', 'data-testid', 'name', 'value'].map(a => e.getAttribute(a))).filter(Boolean);
      rows.push({box, row, label: text(row), attrs});
    }
    return rows;
  };
"""

_HEADER_CARTS_JS = r"""() => [...document.querySelectorAll('[aria-label^="Open "]')].map(b => {
  const m = (b.getAttribute('aria-label') || '').match(/^Open (.+), (\d+) items?$/);
  const icon = b.querySelector('[data-testid^="cart-"]');
  return m && icon ? {name: m[1], count: +m[2], testid: icon.getAttribute('data-testid')} : null;
}).filter(Boolean)"""

_SHOWS_TEXT_JS = "(name) => {" + _JS_LIB + r"""
  return [...document.querySelectorAll('body *')].some(e => own(e) === name && !e.closest(CONSENT) && shown(e));
}"""

# Marks the track's own buy button with data-tc-buy and returns its text and position.
# Buttons in rows that link to other tracks (related tracks, a playing track) are skipped:
# such a row is the first element around the button with a link to another track, and it
# is short and doesn't hold the page's title. Of the rest, the top-left one wins.
_BUY_JS = "(src) => {" + _JS_LIB + r"""
  const re = new RegExp(src, 'i');
  unmark('data-tc-buy');
  const tid = (location.pathname.match(/\/track\/[^/]+\/(\d+)/) || [])[1];
  const h1 = [...document.querySelectorAll('h1')].find(shown);
  const otherTrack = x => [...x.querySelectorAll('a[href*="/track/"]')].some(a => {
    const m = (a.getAttribute('href') || '').match(/\/track\/[^/?#]+\/(\d+)/);
    return m && m[1] !== tid;
  });
  const elsewhere = e => {
    for (let x = e.parentElement; x && x !== document.body; x = x.parentElement)
      if (otherTrack(x)) return !(h1 && x.contains(h1)) && x.getBoundingClientRect().height < 400;
    return false;
  };
  const hits = [...document.querySelectorAll('button, [role=button], a')].filter(e => {
    if (e.closest(CONSENT) || !shown(e) || elsewhere(e)) return false;
    const t = text(e), tag = (e.getAttribute('data-testid') || '') + ' ' + (typeof e.className === 'string' ? e.className : '');
    return (t.length <= 30 && re.test(t)) || /add-?to-?cart/i.test(tag);
  });
  const inner = hits.filter(e => !hits.some(o => o !== e && e.contains(o)));
  const box = e => e.getBoundingClientRect();
  inner.sort((a, b) => Math.abs(box(a).top - box(b).top) > 8 ? box(a).top - box(b).top : box(a).left - box(b).left);
  if (!inner.length) return null;
  inner[0].setAttribute('data-tc-buy', '');
  const r = box(inner[0]);
  return {text: text(inner[0]), x: r.left, y: r.top, w: r.width, h: r.height};
}"""

# Marks the down arrow drawn against the buy button's right edge with data-tc-caret.
_CARET_JS = "() => {" + _JS_LIB + r"""
  unmark('data-tc-caret');
  const buy = document.querySelector('[data-tc-buy]');
  if (!buy) return null;
  const b = buy.getBoundingClientRect();
  const fits = e => {
    if (!e || e.nodeType !== 1 || e === buy || e.contains(buy) || buy.contains(e)) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.width <= 80 && r.left >= b.left + b.width / 2
      && r.left <= b.right + 24 && r.top < b.bottom && r.bottom > b.top;
  };
  const CLICK = 'button, [role=button], [aria-haspopup], [aria-expanded], a';
  let caret = null;
  for (let e = buy, i = 0; e && i < 3 && !caret; e = e.parentElement, i++)
    for (let s = e.nextElementSibling; s && !caret; s = s.nextElementSibling)
      caret = [s, ...s.querySelectorAll(CLICK)].find(fits) || null;
  if (!caret) {
    const at = document.elementFromPoint(Math.min(b.right + 6, innerWidth - 1), b.top + b.height / 2);
    const c = at && (at.closest(CLICK) || at);
    if (fits(c)) caret = c;
  }
  if (!caret) return null;
  caret.setAttribute('data-tc-caret', '');
  return [caret.getAttribute('aria-label'), caret.getAttribute('data-testid'),
    ...[...caret.querySelectorAll('[data-testid]')].map(x => x.getAttribute('data-testid'))].filter(Boolean).join(' ')
    || caret.tagName.toLowerCase();
}"""

# Whether the cart list is open: "boxes" when rows with checkboxes name your carts, "open"
# when "Main Cart" shows without a checkbox this version knows, else "".
_MENU_JS = "(names) => {" + _JS_LIB + r"""
  const known = r => r.attrs.some(a => a.startsWith('cart-'))
    || names.some(n => r.label === n || r.label.includes(n) || (short(r) && short(r).length >= 4 && n.startsWith(short(r))));
  if (cartRows().some(known)) return 'boxes';
  return [...document.querySelectorAll('body *')].some(e => /^(main cart|hold bin)$/i.test(own(e)) && shown(e)) ? 'open' : '';
}"""

# Finds the row for cart `name` in the open list and marks its checkbox (data-tc-box), row
# (data-tc-row) and label (data-tc-label). `carts` is every cart's full name in the
# header's order, used when the list shortens several names to the same beginning.
_CART_BOX_JS = "([name, carts]) => {" + _JS_LIB + r"""
  ['data-tc-box', 'data-tc-row', 'data-tc-label'].forEach(unmark);
  const rows = cartRows(), labels = rows.map(r => r.label);
  const ticked = rows.filter(r => state(r.box) === true).map(r => r.label);
  const tiers = [
    ['icon', r => r.attrs.includes('cart-' + name)],
    ['name', r => r.label === name || r.attrs.includes(name)],
    ['text', r => name.length >= 3 && r.label.includes(name)],
    ['shortened name', r => { const p = short(r); return p !== null && p.length >= 6 && name.startsWith(p); }],
  ];
  for (const [how, test] of tiers) {
    const hit = rows.filter(test);
    if (!hit.length) continue;
    let pick = hit.length === 1 ? hit[0] : null, byOrder = false;
    if (how === 'shortened name' && carts.length) {
      // Carts shown with the same beginning are told apart by their order, which the
      // header's full list shares with this one.
      const p = short(hit[0]);
      const same = carts.filter(c => c.startsWith(p) && !labels.includes(c));
      pick = null;
      if (hit.every(r => short(r) === p) && same.length === hit.length && same.includes(name)) {
        pick = hit[same.indexOf(name)];
        byOrder = hit.length > 1;
      }
    }
    if (!pick) return {ok: false, ambiguous: true, rows: labels,
                       error: "can't tell which cart in the list is " + name + ' (' + hit.map(r => r.label).join(', ') + ')'};
    pick.box.setAttribute('data-tc-box', '');
    pick.row.setAttribute('data-tc-row', '');
    const lab = pick.box.closest('label') || (pick.box.id && document.querySelector('label[for="' + CSS.escape(pick.box.id) + '"]'));
    if (lab) lab.setAttribute('data-tc-label', '');
    const r = pick.box.getBoundingClientRect();
    const at = r.width >= 4 && r.height >= 4 ? document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) : null;
    const direct = !!at && (at === pick.box || pick.box.contains(at));
    return {ok: true, how, byOrder, direct, checked: state(pick.box), label: pick.label, rows: labels, ticked};
  }
  return {ok: false, rows: labels, error: rows.length ? 'no ' + name + ' in the cart list (it shows ' + labels.join(', ') + ')'
                                                      : 'the cart list has no checkboxes'};
}"""

# State of the marked checkbox: true, false, null (can't tell) or "gone" (the list closed).
_BOX_STATE_JS = "() => {" + _JS_LIB + r"""
  const box = document.querySelector('[data-tc-box]');
  if (!box || !shown(document.querySelector('[data-tc-row]') || box)) return 'gone';
  return state(box);
}"""


class NotLoggedIn(RuntimeError):
    """Beatport shows you logged out in the tool's browser window."""


LOGGED_OUT = ("Beatport shows you logged out in the tool's browser window, so no tracks were added. Run "
              "`track-curator login`, log in in the window it opens and press Enter, then run the cart step "
              "again (if logging in keeps failing there, `track-curator login --reset` starts a fresh profile).")

_LOG_IN_JS = "() => {" + _JS_LIB + r"""
  return [...document.querySelectorAll('a, button, [role=button]')]
    .some(e => !e.closest(CONSENT) && shown(e) && /^log\s*in$/i.test(text(e)));
}"""


def logged_out(page) -> bool:
    """Whether Beatport shows you logged out: an account page sent you to the home page or a
    login page (".../?next=/account/carts"), or the page offers "Log In" and lists no carts."""
    url = page.url.lower()
    if "next=" in url or "login" in url or "/auth/" in url:
        return True
    if _header_carts(page):
        return False
    try:
        return bool(page.evaluate(_LOG_IN_JS))
    except Exception:
        return False


def _header_carts(page) -> list[dict]:
    """Your carts with their item counts, from the hidden cart list in Beatport's header."""
    try:
        carts = page.evaluate(_HEADER_CARTS_JS) or []
    except Exception:
        return []
    seen: set[str] = set()
    return [c for c in carts if not (c["name"] in seen or seen.add(c["name"]))]


def _count(carts: list[dict], name: str) -> Optional[int]:
    return next((c["count"] for c in carts if c["name"] == name or c["testid"] == f"cart-{name}"), None)


def _has_cart(page, name: str) -> bool:
    """Whether you have a cart called `name`: in the header's cart list, or shown on the page."""
    if _count(_header_carts(page), name) is not None:
        return True
    try:
        return bool(page.evaluate(_SHOWS_TEXT_JS, name))
    except Exception:
        return False


def _create_cart(page, name: str, log: Callable[[str], None]) -> str:
    btn = _first_visible([
        page.get_by_role("button", name=re.compile(r"new cart", re.I)),
        page.get_by_text(re.compile(r"^\s*\+?\s*new cart\s*$", re.I)),
    ])
    if btn is None:
        raise RuntimeError("no New Cart button on Cart Preferences")
    btn.click()
    field = _first_visible([
        page.get_by_role("dialog").locator("input"),
        page.get_by_placeholder(re.compile(r"name", re.I)),
        page.locator("input[name*='name' i]"),
        page.locator("input[type='text']:not([placeholder*='search' i]):not([name*='search' i])"),
    ])
    if field is None:
        raise RuntimeError("no name box after clicking New Cart")
    maxlen = field.get_attribute("maxlength")
    if maxlen and maxlen.isdigit() and int(maxlen) < len(name):
        log(f"  ! Beatport allows {maxlen} characters in a cart name; using {name[:int(maxlen)]!r}")
        name = name[: int(maxlen)]
    field.fill(name)
    save = _first_visible([
        page.get_by_role("button", name=re.compile(r"^\s*(save|create|ok)\s*$", re.I)),
        page.locator("button[type='submit']"),
    ])
    if save is None:
        field.press("Enter")
    else:
        save.click()
    if not _poll(page, lambda: _has_cart(page, name), 8):
        page.reload(wait_until="domcontentloaded")
        if not _poll(page, lambda: _has_cart(page, name), 15):
            raise RuntimeError("the new cart didn't show up on Cart Preferences")
    log(f"  Created the Beatport cart {name}")
    return name


_CONTROLS_JS = "(name) => {" + _JS_LIB + r"""
  const box = e => { const r = e.getBoundingClientRect(); return [r.left, r.top, r.width, r.height].map(Math.round); };
  const cls = e => (typeof e.className === 'string' ? e.className : '').slice(0, 120);
  const clean = s => s.replace(/\S+@\S+\.\w+/g, '[email]');
  const els = [...document.querySelectorAll('button, input, a, label, li, [role], [aria-checked], [aria-haspopup], '
    + '[aria-expanded], [data-testid], [data-tc-buy], [data-tc-caret], [data-tc-box], [data-tc-row]')].filter(e => !e.closest(CONSENT));
  const controls = [...els.filter(shown), ...els.filter(e => !shown(e))].slice(0, 600).map(e => ({
    tag: e.tagName.toLowerCase(), shown: shown(e), box: box(e), text: shown(e) ? clean(text(e).slice(0, 80)) : '',
    aria: e.getAttribute('aria-label'), testid: e.getAttribute('data-testid'), title: e.getAttribute('title'),
    role: e.getAttribute('role'), type: e.getAttribute('type'), placeholder: e.getAttribute('placeholder'),
    maxlength: e.getAttribute('maxlength'), checked: e.matches('input') ? e.checked : e.getAttribute('aria-checked'),
    popup: e.getAttribute('aria-haspopup'), expanded: e.getAttribute('aria-expanded'),
    picked: ['data-tc-buy', 'data-tc-caret', 'data-tc-box', 'data-tc-row', 'data-tc-label'].filter(a => e.hasAttribute(a)).join(' '),
    cls: cls(e)}));
  const stem = (name || '').slice(0, 8).toLowerCase();
  const texts = [...document.querySelectorAll('body *')].filter(e => !e.closest(CONSENT)).map(e => [e, own(e)])
    .filter(([e, t]) => t && t.length <= 60 && (/cart|bin/i.test(t) || (stem && t.toLowerCase().startsWith(stem))) && shown(e))
    .slice(0, 100).map(([e, t]) => ({tag: e.tagName.toLowerCase(), text: clean(t), box: box(e), cls: cls(e),
      parent: e.parentElement ? e.parentElement.tagName.toLowerCase() + ' ' + cls(e.parentElement) : ''}));
  return {controls, texts};
}"""


def _save_controls(page, path: Path, name: str = "") -> bool:
    """Write the page's controls (labels, roles, positions: no page source, cookies or
    tokens) plus a screenshot, so a selector that stopped working can be fixed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = False
    try:
        page.screenshot(path=str(path.with_suffix(".png")), full_page=True)
        saved = True
    except Exception:
        pass
    try:
        path.write_text(json.dumps({"url": page.url, **page.evaluate(_CONTROLS_JS, name)}, indent=1))
        saved = True
    except Exception:
        pass
    return saved


def ensure_cart(page, name: str, log: Callable[[str], None] = print,
                debug_dir: Optional[Path] = None) -> tuple[str, bool]:
    """Find your cart called `name`, or create it on Cart Preferences.

    Returns (the cart's name, whether it exists now). The name comes back shorter when
    Beatport limits the length of cart names.
    """
    if "/account/carts" not in page.url:
        page.goto(CARTS_URL, wait_until="domcontentloaded")
    new_cart = page.get_by_role("button", name=re.compile(r"new cart", re.I)).first
    _poll(page, lambda: _header_carts(page) or new_cart.is_visible(), 15)
    if _poll(page, lambda: _has_cart(page, name), 3):
        log(f"  Using your Beatport cart {name}")
        return name, True
    try:
        return _create_cart(page, name, log), True
    except Exception as e:
        log(f"  ! couldn't create the cart {name} by itself: {_first_line(e)}")
        if debug_dir and _save_controls(page, debug_dir / "beatport-cart-page.json", name):
            log(f"    (saved the page's button labels and a screenshot to {debug_dir}/beatport-cart-page.*)")
        return name, False


OWNED = "you own it already"


class OwnedTrack(RuntimeError):
    """You bought the track already: its page shows Download instead of a buy button, or
    Beatport asks whether to buy it again when it is put in a cart."""


_REBUY_JS = r"""() => /previously purchased|repurchase/i.test(document.body.innerText || '')"""


_OWNED_JS = "() => {" + _JS_LIB + r"""
  return [...document.querySelectorAll('button, [role=button], a')].some(e =>
    !e.closest(CONSENT) && shown(e) && /^download$/i.test(text(e)));
}"""


def _buy_button(page, seconds: float = 15) -> dict:
    buy = _poll(page, lambda: page.evaluate(_BUY_JS, BUY_TEXT), seconds)
    if not buy:
        try:
            owned = page.evaluate(_OWNED_JS)
        except Exception:
            owned = False
        if owned:
            raise OwnedTrack("no buy button on the track page: it shows Download, so you own it already")
        raise RuntimeError("no buy button on the track page")
    return buy


def _open_cart_menu(page, names: list[str]) -> None:
    """Open the list of carts behind the down arrow next to the track's buy button."""
    def menu():
        return page.evaluate(_MENU_JS, names)

    if menu() == "boxes":
        return
    _buy_button(page)
    if page.evaluate(_CARET_JS):
        try:
            page.locator("[data-tc-caret]").first.click(timeout=3000)
        except Exception:
            pass
        if _poll(page, lambda: menu() == "boxes", 3):
            return
    if menu() != "open":
        # Nothing opened: click just right of the buy button, where the arrow is drawn.
        buy = _buy_button(page, 3)
        page.mouse.click(buy["x"] + buy["w"] + 6, buy["y"] + buy["h"] / 2)
        if _poll(page, lambda: menu() == "boxes", 3):
            return
    if menu() == "open":
        raise CartPageError("the cart list opened, but this version can't find its checkboxes")
    raise CartPageError("the arrow next to the buy button didn't open a list of carts")


def _find_box(page, cart: str, names: list[str]) -> dict:
    found = page.evaluate(_CART_BOX_JS, [cart, names])
    if found.get("ambiguous"):
        raise _StopCart(found["error"])
    if not found.get("ok"):
        raise CartPageError(found.get("error") or f"no {cart} in the cart list")
    return found


def _click_box(page, direct: bool) -> bool:
    """Click the marked checkbox: itself when it takes clicks, else its label or its row.
    Returns whether a click went through."""
    ways = [("[data-tc-box]", False)] if direct else []
    ways += [("[data-tc-label]", False), ("[data-tc-row]", False), ("[data-tc-box]", True)]
    for sel, force in ways:
        loc = page.locator(sel).first
        try:
            if loc.count():
                loc.click(timeout=2000, force=force)
                return True
        except Exception:
            continue
    return False


def _settle(page, cart: str, names: list[str], want: bool, before: Optional[int] = None) -> Optional[bool]:
    """The clicked box's state once it shows `want`, or after 6 seconds: True, False, or
    None when it can't be told.

    The list may close or redraw when clicked, and Beatport takes a moment to save, so once
    the box disappears the list is reopened for every look. When ticking, the cart's count
    in the header going up also counts.
    """
    end = time.monotonic() + 6
    reopen = False
    while True:
        try:
            state = page.evaluate(_BOX_STATE_JS)
            if state == "gone" or (reopen and state != want):
                reopen = True
                page.keyboard.press("Escape")
                _open_cart_menu(page, names)
                state = _find_box(page, cart, names)["checked"]
        except CartPageError:
            raise
        except Exception:
            state = not want  # mid-redraw: look again
        if state is None or state == want:
            return state
        if want and before is not None and (_count(_header_carts(page), cart) or 0) > before:
            return True
        if time.monotonic() >= end:
            return state
        page.wait_for_timeout(300)


def _tick(page, cart: str, names: list[str], before: Optional[int], direct: bool) -> Optional[bool]:
    """Tick the marked checkbox. True once it shows ticked, None when its state can't be read.

    If it still shows unticked, the page is reloaded and checked again before another click,
    so a slow save is never clicked a second time (which would untick it).
    """
    for _ in range(2):
        if not _click_box(page, direct):
            raise CartPageError("the cart's checkbox can't be clicked")
        state = _settle(page, cart, names, True, before)
        if state is not False:
            return state
        page.reload(wait_until="domcontentloaded")
        _open_cart_menu(page, names)
        if _find_box(page, cart, names)["checked"]:
            return True
    return False


class NotSaved(RuntimeError):
    """Beatport answered the tick with an error, or took it back."""


class _Saves:
    """The calls a click sets off on the page (POST and the like, to the site itself).

    Beatport's cart list shows a box ticked at once and saves it a moment later; leaving the
    page before the save is through loses it, so wait() holds on until the calls are done.
    """

    QUIET = 1.5  # seconds without a new call (from the click on) before the save counts as done
    LIMIT = 12.0

    def __init__(self, page):
        self.page = page
        self.pending: set = set()
        self.failed: list[str] = []
        self.last = time.monotonic()
        host = urllib.parse.urlsplit(page.url).hostname or ""
        self.site = host if host.replace(".", "").isdigit() else ".".join(host.split(".")[-2:])
        self._on = [("request", self._start), ("requestfinished", self._end), ("requestfailed", self._fail),
                    ("response", self._answer)]
        for event, fn in self._on:
            page.on(event, fn)

    def _ours(self, r) -> bool:
        host = urllib.parse.urlsplit(r.url).hostname or ""
        return (r.method != "GET" and r.resource_type in ("fetch", "xhr")
                and (host == self.site or host.endswith("." + self.site)))

    def _start(self, r) -> None:
        if self._ours(r):
            self.pending.add(r)
            self.last = time.monotonic()

    def _end(self, r) -> None:
        if r in self.pending:
            self.pending.discard(r)
            self.last = time.monotonic()

    def _fail(self, r) -> None:
        if r in self.pending:
            self._end(r)
            if "cart" in r.url.lower():
                self.failed.append(f"{r.method} {urllib.parse.urlsplit(r.url).path} failed")

    def _answer(self, resp) -> None:
        r = resp.request
        if self._ours(r) and resp.status >= 400 and "cart" in r.url.lower():
            self.failed.append(f"{r.method} {urllib.parse.urlsplit(r.url).path}: HTTP {resp.status}")

    def wait(self) -> None:
        end = time.monotonic() + self.LIMIT
        while time.monotonic() < end and (self.pending or time.monotonic() - self.last < self.QUIET):
            self.page.wait_for_timeout(100)

    def close(self) -> None:
        for event, fn in self._on:
            try:
                self.page.remove_listener(event, fn)
            except Exception:
                pass


class DuplicateCart(RuntimeError):
    """Two of your carts have the name of the cart to fill."""


class _Halt(RuntimeError):
    """A click did something to the wrong cart, or couldn't be undone: stop every cart."""


def _shown(name: str) -> str:
    return {"cart": "Main Cart", "hold-bin": "Hold Bin", "hold_bin": "Hold Bin"}.get(name, name)


class _CartData:
    """Your carts as Beatport's own pages load them. Every page asks GET /v4/my/carts/<id>/ for
    each cart, which gives its name, track ids and item count; a click in a track's cart list
    adds (POST /v4/my/carts/<id>/items/) or, when the page knows the track is in that cart,
    takes it out (DELETE /v4/my/carts/<id>/items/<item>/). Only those cart calls are looked at,
    and only ids, names and counts are kept: nothing else of what Beatport sends is read.
    """

    CART = re.compile(r"/v4/my/carts/(\d+)/$")
    ITEMS = re.compile(r"/v4/my/carts/(\d+)/items/(?:\d+/)?$")

    def __init__(self, page):
        self.page = page
        self.carts: dict[int, dict] = {}  # id -> {"name", "tracks": set of track ids, "count", "at"}
        self.calls: list[tuple[str, int, int, Any]] = []  # (method, cart id, status, response) since mark()
        self.pending: set = set()
        self._queue: list = []
        self._on = [("request", self._request), ("response", self._response), ("requestfailed", self._failed)]
        for event, fn in self._on:
            page.on(event, fn)

    @property
    def seen(self) -> bool:
        self.drain()
        return bool(self.carts)

    def _path(self, url: str) -> str:
        return urllib.parse.urlsplit(url).path

    def _request(self, r) -> None:
        if r.method in ("POST", "DELETE", "PUT", "PATCH") and self.ITEMS.search(self._path(r.url)):
            self.pending.add(r)

    def _response(self, resp) -> None:
        r = resp.request
        path = self._path(resp.url)
        if r.method == "GET" and resp.status == 200 and self.CART.search(path):
            self._queue.append((time.monotonic(), resp))
        elif r in self.pending:
            self.pending.discard(r)
            self.calls.append((r.method, int(self.ITEMS.search(path).group(1)), resp.status, resp))

    def _failed(self, r) -> None:
        if r in self.pending:
            self.pending.discard(r)
            self.calls.append((r.method, int(self.ITEMS.search(self._path(r.url)).group(1)), 0, None))

    def drain(self) -> None:
        queue, self._queue = self._queue, []
        for at, resp in queue:
            try:
                d = resp.json()
                cid = int(d["id"])
                tracks = {int(t) for t in d["track_ids"]}
            except Exception:
                continue
            if cid in self.carts and self.carts[cid]["at"] > at:
                continue
            count = (d.get("summary") or {}).get("item_count")
            self.carts[cid] = {"name": str(d.get("name") or ""), "tracks": tracks, "at": at,
                               "count": count if isinstance(count, int) else len(tracks)}

    def entry(self, name: str, since: float = 0.0, timeout: float = 0.0) -> tuple[Optional[int], Optional[dict]]:
        """(id, data) of your cart called `name` as loaded at or after `since`, waiting up to
        `timeout` seconds for the page to load it; (None, None) if it doesn't."""
        end = time.monotonic() + timeout
        while True:
            self.drain()
            hits = [(cid, e) for cid, e in self.carts.items() if e["name"] == name]
            if len(hits) > 1:
                raise DuplicateCart(f"Beatport has {len(hits)} carts called {name}: delete or rename the extra "
                                    f"ones in Cart Preferences, then run the cart step again")
            if hits and hits[0][1]["at"] >= since:
                return hits[0]
            if time.monotonic() >= end:
                return None, None
            self.page.wait_for_timeout(150)

    def others(self, track_id: Optional[int], name: str) -> list[str]:
        return sorted(_shown(e["name"]) for e in self.carts.values() if track_id in e["tracks"] and e["name"] != name)

    def mark(self) -> None:
        self.calls = []

    def result(self, timeout: float = 12.0) -> list[tuple[str, int, int, Any]]:
        """The cart calls since mark(), once they are answered (at most `timeout` seconds)."""
        end = time.monotonic() + timeout
        quiet = None
        while time.monotonic() < end:
            if self.calls and not self.pending:
                quiet = quiet or time.monotonic()
                if time.monotonic() - quiet >= 0.5:
                    break
            else:
                quiet = None
            self.page.wait_for_timeout(100)
        return list(self.calls)

    def close(self) -> None:
        for event, fn in self._on:
            try:
                self.page.remove_listener(event, fn)
            except Exception:
                pass


def _says(resp) -> str:
    """The start of an error answer to a cart call (Beatport's own message, like "This item is
    already in your cart")."""
    try:
        d = resp.json()
        if isinstance(d, dict):
            for k in ("detail", "message", "error", "non_field_errors"):
                if d.get(k):
                    v = d[k]
                    return " ".join(str(x) for x in v)[:120] if isinstance(v, list) else str(v)[:120]
        return ""
    except Exception:
        return ""


def _add_by_data(page, cart: str, names: list[str], info: Optional[dict], data: _CartData,
                 since: float, track_id: Optional[int]) -> str:
    """Add the open track page's track to `cart`, going by the cart data the page loads: no
    click when the cart has it already, and a click that takes it out puts it straight back."""
    cid, entry = data.entry(cart, since, timeout=15)
    if entry is None:
        raise CartPageError(f"the page didn't load what is in {cart}")
    if info is not None:
        info["also"] = data.others(track_id, cart)
    if track_id in entry["tracks"]:
        return "already"

    def click() -> list:
        _open_cart_menu(page, names)
        found = _find_box(page, cart, names)
        data.mark()
        if not _click_box(page, found["direct"]):
            raise CartPageError("the cart's checkbox can't be clicked")
        return data.result()

    calls = click()
    wrong = [c for c in calls if c[1] != cid]
    if wrong:
        where = ", ".join(sorted({_shown(data.carts.get(c[1], {}).get("name") or str(c[1])) for c in wrong}))
        raise _Halt(f"the click changed {where} instead of {cart}: look at {where} on Beatport")
    if any(m == "DELETE" and 200 <= st < 300 for m, _, st, _r in calls):
        # The page knew the track was in the cart after all, and the click took it out: put it back.
        entry["tracks"].discard(track_id)
        calls = click()
        if not any(m == "POST" and 200 <= st < 300 for m, _, st, _r in calls):
            raise _Halt(f"a click took it out of {cart}, and putting it back failed: add it to {cart} by hand")
        entry["tracks"].add(track_id)
        if info is not None:
            info["restored"] = True
        return "already"
    if any(m == "POST" and 200 <= st < 300 for m, _, st, _r in calls):
        entry["tracks"].add(track_id)
        return "added"
    refused = [c for c in calls if c[2] >= 400 or c[2] == 0]
    if refused:
        m, _, st, resp = refused[0]
        said = _says(resp) if resp is not None else ""
        if m == "POST" and st == 400 and "already" in said.lower():
            entry["tracks"].add(track_id)
            return "already"
        if m == "POST" and st == 400 and (re.search(r"purchased", said, re.I) or _poll(page, lambda: page.evaluate(_REBUY_JS), 2)):
            # Beatport asks whether to buy it again; the question is left unanswered.
            raise OwnedTrack(f"Beatport says you bought it before, so it isn't added: {OWNED}")
        raise NotSaved(f"Beatport didn't save it ({m} {'HTTP ' + str(st) if st else 'got no answer'}"
                       + (f": {said}" if said else "") + ")")
    raise NotSaved("Beatport didn't save it (the click set off no cart call)")


def _add_here(page, cart: str, info: Optional[dict] = None, data: Optional[_CartData] = None,
              since: float = 0.0, track_id: Optional[int] = None) -> str:
    """Tick `cart` in the list under the buy button's down arrow on the open track page, and
    wait until Beatport has saved it.

    Returns "added", "already", or "unconfirmed" when Beatport gives no sign either way.
    info, when given, gets "also": the other carts the track is in.
    """
    _buy_button(page)
    header = _poll(page, lambda: _header_carts(page), 3) or []
    names = [c["name"] for c in header] or ["Main Cart", "Hold Bin"]
    names = names + [cart] if cart not in names else names
    if data is not None and data.seen:
        return _add_by_data(page, cart, names, info, data, since, track_id)
    if not TRUST_BOXES:
        raise CartPageError("Beatport's pages didn't load what is in your carts")
    before = _count(header, cart)
    _open_cart_menu(page, names)
    found = _find_box(page, cart, names)
    if info is not None:
        info["also"] = [x for x in found.get("ticked") or [] if x != found.get("label")]
    if found["checked"] is True:
        return "already"
    saves = _Saves(page)
    try:
        state = _tick(page, cart, names, before, found["direct"])
        if state is not False:
            saves.wait()
            if saves.failed:
                raise NotSaved(f"Beatport didn't save it ({saves.failed[0]})")
            try:
                if page.evaluate(_BOX_STATE_JS) is False:  # the list took the tick back
                    raise NotSaved("Beatport didn't save it (the box unticked itself)")
            except NotSaved:
                raise
            except Exception:
                pass
    finally:
        saves.close()
    if state is False:
        raise RuntimeError("the cart's checkbox didn't stay ticked")
    if not found["byOrder"]:
        return "added" if state else "unconfirmed"
    # Picked by position among carts the list shows with the same shortened name: check
    # that this cart's count went up, not another one's.
    def changed():
        now = _header_carts(page)
        return now if any(c["count"] != _count(header, c["name"]) for c in now) else None

    now = _poll(page, changed, 2.5)
    if not now:
        page.reload(wait_until="domcontentloaded")
        now = _poll(page, changed, 8)
    if not now or before is None or (_count(now, cart) or 0) > before:
        return "added"
    wrong = ", ".join(c["name"] for c in now if c["count"] > (_count(header, c["name"]) or 0)) or "another cart"
    undone = False
    try:  # take it back out
        _open_cart_menu(page, names)
        again = _find_box(page, cart, names)
        if again["checked"] and _click_box(page, again["direct"]):
            undone = _settle(page, cart, names, False) is False
    except Exception:
        pass
    raise _StopCart(
        f"it went into {wrong} instead" + (" and was taken back out" if undone else ", so take it out there")
        + f": the cart list shows several carts as \"{found['label']}\" and lists them in another order"
    )


def _fill_default(page, matches: list[BeatportMatch], log: Callable[[str], None]) -> None:
    """Press each track's buy button, which adds it to your default cart."""
    added = 0
    for m in matches:
        m.in_cart, m.cart_error = False, None
        what = f"{m.artists} - {m.name}" + (f" ({m.mix})" if m.mix else "")
        try:
            page.goto(m.url, wait_until="domcontentloaded")
            buy = _buy_button(page)
            if re.search(r"in cart", buy["text"], re.I):
                m.in_cart = True
                log(f"  = already in one of your carts: {what}")
                continue
            page.locator("[data-tc-buy]").first.click(timeout=5000)
            page.wait_for_timeout(1500)
            m.in_cart = True
            added += 1
            log(f"  + cart: {what}")
        except Exception as e:
            m.cart_error = _first_line(e)
            log(f"  ! couldn't add {what}: {m.cart_error}")
    log(f"  Added {added} of {len(matches)} tracks to your default cart.")


def fill_cart(
    matches: list[BeatportMatch],
    browser,
    cart_name: str = "",
    log: Callable[[str], None] = print,
    ask: Callable[[str], Any] = input,
    debug_dir: Optional[Path] = None,
) -> None:
    """Put the matches in your Beatport cart called `cart_name` by ticking it in each track's
    cart list (the down arrow next to the buy button). With no cart name, press each buy
    button instead, which adds to your default cart."""
    if cart_name:
        fill_carts([(cart_name, matches)], browser, log, ask, debug_dir)
        return
    page = browser.page
    _log_in(page, WEB, ask)
    _fill_default(page, matches, log)


def fill_carts(
    carts: list[tuple[str, list[BeatportMatch]]],
    browser,
    log: Callable[[str], None] = print,
    ask: Callable[[str], Any] = input,
    debug_dir: Optional[Path] = None,
) -> None:
    """Fill several named carts (one per episode, say), each like fill_cart, with one login
    prompt for all of them. A problem that would hit every cart (a lost login, a bot check,
    a cart list this version can't use) stops them all."""
    page = browser.page
    data = _CartData(page)
    try:
        _log_in(page, CARTS_URL, ask)
        others = {c["name"]: c["count"] for c in _poll(page, lambda: _header_carts(page), 8) or []}
        if _poll(page, lambda: data.seen, DATA_WAIT):
            _say_carts(data, [n for n, _ in carts], log)
        elif TRUST_BOXES:
            data.close()
            data = None
        else:
            raise CartPageError("Beatport's pages didn't load what is in your carts, which this version needs to "
                                "tell which tracks a cart has already; nothing was added")
        state = {"in_row": 0, "stuck": 0, "saved": False, "worked": False, "added_any": False}
        try:
            for i, (name, matches) in enumerate(carts, 1):
                if len(carts) > 1:
                    log(f"Cart {i} of {len(carts)}: {name} ({_n(len(matches), 'track')})")
                if not _fill_one(page, name, matches, log, ask, debug_dir, state, data):
                    if len(carts) > 1:
                        log(f"  Not finished: {', '.join(n for n, _ in carts[i - 1:])}")
                    break
        finally:
            _other_carts(page, others, {n for n, _ in carts}, log)
    finally:
        if data is not None:
            data.close()
    if len(carts) > 1:
        ms = [m for _, group in carts for m in group]
        owned = sum(OWNED in (m.cart_error or "") for m in ms)
        failed = sum(bool(m.cart_error) and not m.in_cart for m in ms) - owned
        log(f"All carts: {sum(m.in_cart for m in ms)} of {_n(len(ms), 'track')} are in their carts"
            + (f", {owned} you own already" if owned else "")
            + (f", {failed} couldn't be added (see above)." if failed else "."))


def _say_carts(data: _CartData, names: list[str], log: Callable[[str], None]) -> None:
    """Name the carts to fill that Beatport has twice, and your other carts named like them."""
    data.drain()
    count: dict[str, int] = {}
    for e in data.carts.values():
        count[e["name"]] = count.get(e["name"], 0) + 1
    twice = [n for n in names if count.get(n, 0) > 1]
    if twice:
        log(f"! Beatport has more than one cart called {', '.join(twice)}: those are skipped. Delete or rename the "
            f"extra ones in Cart Preferences, then run the cart step again.")
    stem = os.path.commonprefix(names) if len(names) > 1 else ""
    if len(stem) >= 6:
        like = sorted((e["name"], e["count"]) for e in data.carts.values()
                      if e["name"].startswith(stem) and e["name"] not in names)
        if like:
            log("Your other carts named like these: " + ", ".join(f"{n} ({_n(c, 'item')})" for n, c in like))


def _other_carts(page, before: dict[str, int], filled: set[str], log: Callable[[str], None]) -> None:
    """Name the carts, other than the ones being filled, whose counts changed meanwhile: a tick
    that went into the wrong cart shows up there."""
    if not before:
        return
    try:
        if "/account/carts" not in page.url:
            page.goto(CARTS_URL, wait_until="domcontentloaded")
        now = _poll(page, lambda: _header_carts(page), 8) or []
    except Exception:
        return
    moved = [f"{c['name']} ({before[c['name']]} to {_n(c['count'], 'item')})" for c in now
             if c["name"] in before and c["name"] not in filled and c["count"] != before[c["name"]]]
    if moved:
        log(f"! Other carts changed while filling: {', '.join(moved)}. Tracks may have gone in there; "
            f"look at those carts on Beatport.")


def _log_in(page, url: str, ask: Callable[[str], Any]) -> None:
    page.goto(url, wait_until="domcontentloaded")
    ask("  Log in to Beatport in the browser window if you aren't already, then press Enter here... ")
    if logged_out(page):  # if you logged in just now, the page may still show the old state
        page.goto(url, wait_until="domcontentloaded")
        if not _poll(page, lambda: not logged_out(page), 8):
            raise NotLoggedIn(LOGGED_OUT)


def _fill_one(page, cart_name: str, matches: list[BeatportMatch], log: Callable[[str], None],
              ask: Callable[[str], Any], debug_dir: Optional[Path], state: dict,
              data: Optional[_CartData] = None) -> bool:
    """Put each match in `cart_name`. False: stop, the next carts would fail the same way.

    With the cart data Beatport's pages load (data), tracks the cart has already are left
    alone without opening their pages, and the cart is checked against that data at the end:
    a track missing from it is added again once.
    """
    cart_name, ok = ensure_cart(page, cart_name, log, debug_dir)
    if not ok:
        if state["worked"]:
            return False  # other carts were made fine: something is wrong now, so don't ask
        ask(f"  Create a cart called {cart_name} in the browser window (Cart Preferences > New Cart), "
            f"then press Enter here... ")
        page.goto(CARTS_URL, wait_until="domcontentloaded")
        if not _poll(page, lambda: _has_cart(page, cart_name), 15):
            log(f"  ! still no cart called {cart_name}, so no tracks were added")
            return False
    state["worked"] = True
    if data is None:
        return _fill_by_boxes(page, cart_name, matches, log, debug_dir, state)
    try:
        _, entry = data.entry(cart_name, timeout=10)
    except DuplicateCart as e:
        for m in matches:
            m.in_cart, m.cart_error = False, _first_line(e)
        log(f"  ! {e}")
        return True  # the other carts are fine
    start = entry["count"] if entry else None
    todo = []
    for m in matches:
        m.in_cart, m.cart_error = False, None
        if entry and m.track_id in entry["tracks"]:
            m.in_cart, m.cart = True, cart_name
            also = data.others(m.track_id, cart_name)
            log(f"  = already in {cart_name}: {_what(m)}" + (f" (also in {', '.join(also)})" if also else ""))
        else:
            todo.append(m)
    go_on, added, _ = _add_each(page, cart_name, todo, log, debug_dir, state, data)
    entry = _reload_entry(page, data, cart_name)
    lost = [m for m in added if entry and m.track_id not in entry["tracks"]]
    refused = [m for m in todo if not m.in_cart and (m.cart_error or "").startswith("Beatport didn't save it")]
    if go_on and lost:
        log(f"  Beatport's {cart_name} is missing {_n(len(lost), 'track')} added just now: adding "
            f"{'it' if len(lost) == 1 else 'them'} again")
    if go_on and (lost or refused):
        go_on, _, _ = _add_each(page, cart_name, lost + refused, log, debug_dir, state, data, again=True)
        entry = _reload_entry(page, data, cart_name)
    if entry is None:
        log(f"  ? couldn't check {cart_name} against Beatport's cart data")
        return go_on
    for m in matches:
        if m.in_cart and m.track_id not in entry["tracks"]:
            m.in_cart, m.cart_error = False, f"Beatport doesn't have it in {cart_name} after adding"
    have = sum(m.track_id in entry["tracks"] for m in matches)
    log(f"  Beatport has {have} of this cart's {_n(len(matches), 'track')} in {cart_name} "
        f"({_n(entry['count'], 'item')} in all" + (f", {start} before this run)." if start is not None else ")."))
    return go_on


def _reload_entry(page, data: _CartData, cart_name: str) -> Optional[dict]:
    """The cart's data as Cart Preferences loads it now."""
    since = time.monotonic()
    page.goto(CARTS_URL, wait_until="domcontentloaded")
    try:
        return data.entry(cart_name, since, timeout=15)[1]
    except DuplicateCart:
        return None


def _add_each(page, cart_name: str, matches: list[BeatportMatch], log: Callable[[str], None],
              debug_dir: Optional[Path], state: dict, data: Optional[_CartData] = None,
              again: bool = False) -> tuple[bool, list[BeatportMatch], int]:
    """Open each track's page and put it in the cart. Returns (go on with the next carts,
    the matches added just now, how many were in the cart already)."""
    added: list[BeatportMatch] = []
    already = 0
    for m in matches:
        m.in_cart, m.cart_error = False, None
        what = _what(m)
        info: dict = {}
        try:
            since = time.monotonic()
            page.goto(m.url, wait_until="domcontentloaded")
            got = _add_here(page, cart_name, info, data, since, m.track_id)
        except Exception as e:
            m.cart_error = _first_line(e)
            log(f"  ! couldn't add {what}: {m.cart_error}")
            if isinstance(e, OwnedTrack):  # the page loaded fine: nothing is wrong with the site
                state["in_row"] = 0
                continue
            if debug_dir and not state["saved"]:
                state["saved"] = _save_controls(page, debug_dir / "beatport-track-page.json", cart_name)
                if state["saved"]:
                    log(f"    (saved the track page's controls and a screenshot to {debug_dir}/beatport-track-page.*)")
            if isinstance(e, _Halt):
                log("  Stopped adding, so nothing else changes before you look.")
                return False, added, already
            if isinstance(e, _StopCart):
                log(f"  Stopped adding. Beatport cuts long names short in that list, so rename or delete the "
                    f"older carts whose names start like {cart_name} (Cart Preferences), then run the cart step again.")
                return False, added, already
            state["stuck"] += isinstance(e, CartPageError)
            if state["stuck"] >= 2 and not state["added_any"]:
                log("  Stopped adding: the cart list on track pages doesn't work the way this version expects. "
                    "The files saved above show how the page is built.")
                return False, added, already
            state["in_row"] += 1
            if state["in_row"] >= MAX_FAILS_IN_ROW:
                log(f"  Stopped adding: the last {state['in_row']} tracks all failed, so Beatport may be showing a "
                    f"check or have logged you out. Look at the browser window, then run the cart step again "
                    f"(track-curator cart <run>/result.json); tracks already in {cart_name} are left as they are.")
                return False, added, already
            continue
        state["in_row"] = 0
        if got == "unconfirmed":
            m.cart_error = f"ticked {cart_name}, but Beatport didn't show it as added"
            log(f"  ? {what}: ticked {cart_name}, but Beatport didn't show it as added")
            continue
        m.in_cart, m.cart = True, cart_name
        state["added_any"] = True
        also = f" (also in {', '.join(info['also'])})" if info.get("also") else ""
        if info.get("restored"):
            log(f"  ! {what}: the page knew it was in {cart_name} already, and the click took it out; "
                f"put back in{also}")
        if got == "already":
            already += 1
            if not info.get("restored"):
                log(f"  = already in {cart_name}: {what}{also}")
        else:
            added.append(m)
            log(f"  + {cart_name}{', added again' if again else ''}: {what}{also}")
    return True, added, already


def _fill_by_boxes(page, cart_name: str, matches: list[BeatportMatch], log: Callable[[str], None],
                   debug_dir: Optional[Path], state: dict) -> bool:
    """The stand-in's way (TRUST_BOXES): its cart lists show what is in each cart."""
    start = _count(_header_carts(page), cart_name)
    go_on, added_now, already = _add_each(page, cart_name, matches, log, debug_dir, state)
    n_in = len(added_now) + already
    log(f"  {n_in} of {_n(len(matches), 'track')} {'is' if n_in == 1 else 'are'} in your cart {cart_name}"
        + (f" ({already} already {'was' if already == 1 else 'were'})." if already else "."))
    total = _cart_count(page, cart_name)
    want = (start or 0) + len(added_now)
    retry = [m for m in matches if not m.in_cart and (m.cart_error or "").startswith("Beatport didn't save it")]
    if go_on and total is not None and total < want:
        log(f"  Beatport shows {_n(total, 'item')} in {cart_name}, not {want}: checking the "
            f"{_n(len(added_now), 'track')} added just now again")
        retry = added_now + retry
    if go_on and retry:
        _again(page, cart_name, retry, log)
        total = _cart_count(page, cart_name)
    if total is not None:
        log(f"  Beatport shows {_n(total, 'item')} in {cart_name}"
            + (f" ({start} before this run)." if start is not None else "."))
    return go_on


def _what(m: BeatportMatch) -> str:
    return f"{m.artists} - {m.name}" + (f" ({m.mix})" if m.mix else "")


def _cart_count(page, cart_name: str) -> Optional[int]:
    page.goto(CARTS_URL, wait_until="domcontentloaded")
    return _count(_poll(page, lambda: _header_carts(page), 8) or [], cart_name)


def _again(page, cart_name: str, matches: list[BeatportMatch], log: Callable[[str], None]) -> None:
    """One more look at each track's page: tick the cart where the list doesn't show it ticked
    (a save Beatport lost or refused), and leave it where it does."""
    there = again = 0
    for m in matches:
        try:
            page.goto(m.url, wait_until="domcontentloaded")
            got = _add_here(page, cart_name)
        except Exception as e:
            m.in_cart, m.cart_error = False, _first_line(e)
            log(f"  ! still couldn't add {_what(m)}: {m.cart_error}")
            continue
        if got == "unconfirmed":
            m.in_cart, m.cart_error = False, f"ticked {cart_name}, but Beatport didn't show it as added"
            continue
        m.in_cart, m.cart, m.cart_error = True, cart_name, None
        if got == "already":
            there += 1
        else:
            again += 1
            log(f"  + {cart_name}, added again: {_what(m)}")
    log(f"  Checked again: {there} {'was' if there == 1 else 'were'} in the cart, {again} "
        f"{'was' if again == 1 else 'were'} added again.")
