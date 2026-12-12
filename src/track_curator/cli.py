"""Command line entry point.

  track-curator run "[LUMBERJVCK's Deep Cuts, 1-20]" "[Dirtyphonics @ Rampage Open Air 2026]"
  track-curator run "[LUMBERJVCK's Deep Cuts, 18-18]" --cart        # cart: lumberjvcks_deep_cuts_18_18
  track-curator run --sc-link https://soundcloud.com/<artist>/<set> --cart   # named after the upload
  track-curator run "[Viper Radio, 1-62]" --sc-link https://soundcloud.com/<user>/sets/<playlist> --cart
  track-curator run "[Viper Radio, 1-62]" --sc-link <playlist> --cart --per-episode   # viper_radio_001, ...
  track-curator run "[My Set]" --setlist setlist.txt --cart          # your own tracklist, one per line
  track-curator run --sc-likes 2026-07-01 --tags "DnB, Drum and Bass" --sc-user soundcloud.com/<you> --cart
                                       # your likes since then, by genre: cart sc-likes-DnB-2026-07-01-<today>
  track-curator run -f sets.txt --cart
  track-curator tracklist "[Dirtyphonics @ Rampage Open Air 2026]"   # just print the tracklist
  track-curator tracklist --sc-link https://soundcloud.com/<user>/sets/<playlist> --no-1001  # the playlist's mixes
  track-curator tracklist --sc-likes 2026-07-01 --tags "DnB, Drum and Bass"   # the likes a run would take
  track-curator cart ~/TrackCurator/<run>/result.json                  # fill the Beatport cart later
  track-curator cart ~/TrackCurator/<run>/result.json --per-episode    # one cart per episode
  track-curator gates ~/TrackCurator/<run>/result.json                 # open free-download gates
  track-curator report ~/TrackCurator/<run>/result.json                # rebuild the report page
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import webbrowser
from datetime import date
from pathlib import Path

from . import __version__, config
from .beatport import cart_name_for
from .episodes import upload_title
from .http import Http, status_of
from .inputs import Request, parse_requests
from .likes import Likes, parse_day, parse_tags, profile_url
from .models import BeatportMatch, TrackEntry
from .soundcloud import is_playlist_url
from .textmatch import slugify
from .tracklist_parser import parse_setlist


def today() -> date:
    """Today where you are: the end of --sc-likes's range."""
    return date.today()


class _Usage(ValueError):
    """The command can't run as given (exit status 2)."""


def _check_likes(a, reqs: list[Request]) -> str:
    """Why --sc-likes (or --tags / --sc-user) can't go with the rest of the command line, or ""."""
    if not getattr(a, "sc_likes", None):
        if getattr(a, "tags", None) or getattr(a, "sc_user", None):
            return "--tags and --sc-user go with --sc-likes DATE"
        return ""
    if reqs or any(getattr(a, k, None) for k in ("file", "sc_link", "setlist", "tracklist_url")):
        return "--sc-likes is a run of its own: leave out requests, -f, --sc-link, --setlist and --tracklist-url"
    if getattr(a, "per_episode", False):
        return "--per-episode is for a series of mixes; --sc-likes fills one cart"
    if getattr(a, "offline", False):
        return "--sc-likes reads your likes from SoundCloud each time, so it can't run with --offline"
    return ""


def _likes(a, sc) -> Likes:
    """What --sc-likes asks for, with the profile looked up on SoundCloud, and remembered when it
    was given with --sc-user. Raises _Usage when the date or the profile won't do."""
    end = today()
    try:
        since = parse_day(a.sc_likes, end)
    except ValueError as e:
        raise _Usage(f"--sc-likes: {e}") from None
    who = a.sc_user or config.get("soundcloud_user")
    if not who:
        raise _Usage("Whose likes? Add --sc-user with your SoundCloud profile link (soundcloud.com/<you>); "
                     "it is remembered for the next runs.")
    try:
        url = profile_url(who)
        user = sc.user(url)
    except Exception as e:
        if isinstance(e, ValueError):
            raise _Usage(f"--sc-user: {e}") from None
        if status_of(e) == 404:
            raise _Usage(f"--sc-user: SoundCloud has no profile at {who}") from None
        raise
    likes = Likes(user_url=user.get("permalink_url") or url, since=since, until=end, tags=parse_tags(a.tags),
                  user_id=int(user["id"]), username=user.get("username") or "")
    if a.sc_user:
        config.put("soundcloud_user", likes.user_url)
    return likes


def _out_dir(base: Path, reqs) -> Path:
    name = slugify(" + ".join(r.query or (r.url or r.url_1001 or "") for r in reqs))[:60]
    return base / f"{time.strftime('%Y%m%d-%H%M')}-{name}"


def _read_setlist(path: str) -> list[TrackEntry]:
    if path == "-":
        if sys.stdin.isatty():
            print("Paste the tracklist, then press Ctrl-D on a new line:")
        text = sys.stdin.read()
    else:
        text = Path(path).expanduser().read_text()
    tracks, skipped = parse_setlist(text)
    if skipped:
        print('Skipped these setlist lines, which don\'t read as "Artist - Title":')
        for line in skipped[:10]:
            print(f"  {line}")
        if len(skipped) > 10:
            print(f"  ...and {len(skipped) - 10} more")
    if not tracks:
        print("No tracks in the setlist: put one per line as Artist - Title", file=sys.stderr)
    return tracks


def cmd_run(a) -> int:
    from .pipeline import Curator, Options
    from .report import write_all

    lines = list(a.requests)
    if a.file:
        lines += Path(a.file).read_text().splitlines()
    reqs = parse_requests(lines)
    raw = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
    problem = _check_likes(a, reqs) or _check_links(a, reqs)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    if a.sc_link or a.setlist or a.sc_likes:
        reqs = reqs or [Request(query="")]
    if not reqs:
        print("Nothing to do: give a request like \"[Dirtyphonics @ Rampage Open Air 2026]\", a --sc-link or a --setlist",
              file=sys.stderr)
        return 2
    req = reqs[0]
    if a.tracklist_url:
        req.url_1001 = a.tracklist_url
    if a.sc_link:
        req.url = a.sc_link
    if a.setlist:
        req.setlist = _read_setlist(a.setlist)
        if not req.setlist:
            return 2
    opts = Options(
        out_dir=Path(a.base).expanduser(),  # set below, once the run has a name
        download=not a.no_download,
        beatport=not a.no_beatport,
        use_1001=not a.no_1001,
        browser=a.browser,
        include_layers=not a.skip_layers,
        use_feed=not a.no_feed,
        feed_url=a.feed or "",
    )
    cur = Curator(opts, http=Http(offline=a.offline))
    if a.sc_likes:  # the run and its cart are named after the likes
        try:
            req.likes = _likes(a, cur.sc)
        except _Usage as e:
            print(e, file=sys.stderr)
            return 2
        req.query, raw = req.likes.cart_name, [req.likes.request]
    elif len(reqs) == 1 and not req.query and (req.url or a.setlist):
        # No name typed (no request, or just a link): name the run after the upload or
        # playlist, else after the setlist file.
        if req.url:
            req.query = upload_title(cur.sc, req.url)
        elif a.setlist != "-":
            req.query = Path(a.setlist).stem
        else:
            req.query = time.strftime("setlist %Y-%m-%d %H%M")
        raw = []
    if a.default_cart:
        cart_name = ""
    elif a.per_episode:
        cart_name = a.cart_name or ""  # what the episodes' carts start with, instead of the show's name
    else:
        cart_name = a.cart_name or (req.likes.cart_name if req.likes else cart_name_for(raw or [req.query]))
    out = Path(a.out).expanduser() if a.out else _out_dir(Path(a.base).expanduser(), reqs)
    opts.out_dir = out
    result = cur.run(reqs, raw=raw, cart_name=cart_name)
    result.per_episode = a.per_episode
    paths = write_all(result, out)
    if a.cart:
        from .pipeline import cart_groups, share_cart_state

        groups = cart_groups(result, cart_name, a.per_episode)
        try:
            _cart(groups, out)
        finally:  # record what made it into the carts, also when the step stopped early
            share_cart_state(result, groups)
            paths = write_all(result, out)
    counts: dict[str, int] = {}
    for t in result.tracks:
        counts[t.status] = counts.get(t.status, 0) + 1
    print("\nDone:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    print(f"Report: {paths['html']}")
    if not a.no_open:
        webbrowser.open(paths["html"].as_uri())
    return 0


def _check_links(a, reqs: list[Request]) -> str:
    """Why --sc-link / --setlist / --tracklist-url can't go with these requests, or ""."""
    link = getattr(a, "sc_link", None) or (reqs[0].url if len(reqs) == 1 else None)
    playlist = bool(link) and is_playlist_url(link)
    many = bool(reqs) and len(reqs[0].episodes) > 1
    setlist, tl_url = getattr(a, "setlist", None), getattr(a, "tracklist_url", None)
    if setlist and (len(reqs) > 1 or many):
        return "--setlist is for one set: give at most one request, for one episode"
    if getattr(a, "sc_link", None) and len(reqs) > 1:
        return "--sc-link goes with at most one request"
    if getattr(a, "sc_link", None) and many and not playlist:
        return ("--sc-link with several episodes needs a playlist link (soundcloud.com/<user>/sets/<name>); "
                "this one is a single upload")
    if playlist and (setlist or tl_url):
        return "--setlist and --tracklist-url are for one set, not a playlist"
    return ""


def cmd_tracklist(a) -> int:
    from .pipeline import Curator, Options

    reqs = parse_requests(a.requests)
    problem = _check_likes(a, reqs) or _check_links(a, reqs)
    if problem or not (reqs or a.sc_link or a.sc_likes):
        print(problem or 'Nothing to do: give a request like "[Show, 1-3]", a --sc-link or --sc-likes', file=sys.stderr)
        return 2
    if a.sc_link:
        reqs = reqs or [Request(query="")]
        reqs[0].url = a.sc_link
    cur = Curator(Options(out_dir=Path("."), download=False, beatport=False, use_1001=not a.no_1001, browser=a.browser,
                          use_feed=not a.no_feed, feed_url=a.feed or ""),
                  http=Http(offline=a.offline), log=lambda s: print(s, file=sys.stderr))
    if a.sc_likes:
        try:
            reqs = [Request(query="", likes=_likes(a, cur.sc))]
        except _Usage as e:
            print(e, file=sys.stderr)
            return 2
    try:
        _print_tracklists(cur, reqs)
    finally:
        cur.close()  # the browser window, if a site needed one
    return 0


def _print_tracklists(cur, reqs: list[Request]) -> None:
    for req in reqs:
        for ep in cur.episodes(req):
            cur.fill_tracklist(ep, req)
            print(f"\n## {ep.label}  [{ep.tracklist_source}]")
            if ep.soundcloud_url:
                print(f"   {ep.soundcloud_title}  {ep.soundcloud_url}")
            if ep.podcast_title:
                print(f"   podcast: {ep.podcast_title}")
            if ep.tracklist_url_1001:
                print(f"   1001Tracklists: {ep.tracklist_url_1001}")
            for note in ep.notes:
                print(f"   ({note})")
            for t in ep.tracks:
                ts = f"[{t.timestamp}] " if t.timestamp else ""
                why = cur.upload_note(ep.label, t.position)
                print(f"{'  w/' if t.is_layer else f'{t.position:>3}.'} {ts}{t.display}{'  (ID)' if t.is_id else ''}"
                      + (f"  ({why})" if why else ""))


def _load(path: str) -> dict:
    return json.loads(Path(path).expanduser().read_text())


def _cart(groups: list[tuple[str, list[BeatportMatch]]], debug_dir: Path | None = None) -> None:
    """Fill each (cart name, matches) group; one group named "" is your default cart."""
    from .beatport import fill_cart, fill_carts
    from .browser import Browser

    n = sum(len(ms) for _, ms in groups)
    if not n:
        print("No Beatport matches to add.")
        return
    if len(groups) > 1:
        print(f"\nAdding {n} tracks to {len(groups)} Beatport carts, {groups[0][0]} to {groups[-1][0]}")
    else:
        name = groups[0][0]
        print(f"\nAdding {n} tracks to " + (f"the Beatport cart {name}" if name else "your default Beatport cart"))
    b = Browser()
    try:
        if len(groups) == 1 and not groups[0][0]:
            fill_cart(groups[0][1], b, cart_name="", debug_dir=debug_dir)
        else:
            fill_carts(groups, b, debug_dir=debug_dir)
    finally:
        b.close()


def cmd_cart(a) -> int:
    from .report import load_result, write_all

    from .pipeline import cart_groups, share_cart_state

    path = Path(a.result).expanduser()
    data = _load(str(path))
    result = load_result(path)
    keep = {int(x) for x in a.only.split(",") if x.strip()} if a.only else None
    per_episode = not a.default_cart and (result.per_episode if a.per_episode is None else a.per_episode)
    if a.default_cart:
        cart_name = ""
    elif per_episode:
        cart_name = a.cart_name or (result.cart_name if result.per_episode else "")
    elif a.cart_name:
        cart_name = a.cart_name
    elif "cart_name" not in data:
        cart_name = ""
        print("This run predates named carts, so tracks go to your default cart (use --cart-name NAME for a new one).")
    elif result.per_episode:  # --no-per-episode: one cart, named after the request
        first = result.episodes[0] if result.episodes else None
        cart_name = cart_name_for(result.requests or [(first.show or first.label) if first else ""])
    else:
        cart_name = result.cart_name
    groups = cart_groups(result, cart_name, per_episode, keep)
    try:
        _cart(groups, path.parent)
    finally:  # record what made it into the carts, also when the step stopped early
        share_cart_state(result, groups)
        if per_episode or cart_name:  # the carts this run's tracks are in now
            result.per_episode, result.cart_name = per_episode, cart_name
        paths = write_all(result, path.parent)
    print(f"Report: {paths['html']}")
    return 0


def cmd_login(a) -> int:
    import shutil

    from .browser import Browser
    from .http import DEFAULT_HOME

    if a.reset:
        shutil.rmtree(DEFAULT_HOME / "browser", ignore_errors=True)
        print("Cleared the saved browser profile.")
    from .beatport import CARTS_URL, _poll, logged_out

    b = Browser()
    try:
        b.page.goto("https://www.beatport.com/", wait_until="domcontentloaded")
        input("Log in to Beatport in the browser window, then press Enter here to save the login... ")
        b.page.goto(CARTS_URL, wait_until="domcontentloaded")
        if not _poll(b.page, lambda: not logged_out(b.page), 8):
            print("Beatport still shows you logged out in that window: run track-curator login again.")
            return 1
        print("Logged in: the cart step will use this login.")
    finally:
        b.close()
    return 0


def cmd_setup_browser(a) -> int:
    import subprocess

    return subprocess.call([sys.executable, "-m", "playwright", "install", "chromium"])


def cmd_report(a) -> int:
    from .report import load_result, render_html

    src = Path(a.result).expanduser().resolve()
    out = src.with_name("report.html")
    out.write_text(render_html(load_result(src), str(src)))
    print(f"Report: {out}")
    webbrowser.open(out.as_uri())
    return 0


def cmd_gates(a) -> int:
    data = _load(a.result)
    gates = [t for t in data["tracks"] if (t.get("free_download") or {}).get("kind") == "gate"]
    if not gates:
        print("No gated free downloads in this run.")
        return 0
    print(f"Opening {len(gates)} free-download pages. Finish each one in your browser; files land in your Downloads folder.")
    for t in gates:
        e = t["entry"]
        print(f"  {e['artist']} - {e['title']}: {t['free_download']['url']}")
        webbrowser.open_new_tab(t["free_download"]["url"])
        if a.pause:
            input("    Enter for the next one... ")
    return 0


def _likes_args(p) -> None:
    p.add_argument("--sc-likes", metavar="DATE",
                   help="your SoundCloud likes from DATE (2026-07-01) through today instead of a mix, kept "
                        "by --tags; the cart is sc-likes-<first tag>-<DATE>-<today>")
    p.add_argument("--tags", action="append", metavar="LIST",
                   help='with --sc-likes, the genres to keep, comma-separated: "DnB, Drum and Bass, Drum & Bass", '
                        "matched to each like's genre and tags (spelling, case and & / and / n don't matter); "
                        "without it, every genre")
    p.add_argument("--sc-user", metavar="PROFILE",
                   help="with --sc-likes, whose likes: a SoundCloud profile link or name (remembered for next time)")


def _feed_args(p) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--feed", metavar="URL",
                   help="the show's podcast feed (RSS), whose episode notes may list the tracks; "
                        "by default it is looked up in Apple's podcast directory by the show's name")
    g.add_argument("--no-feed", action="store_true", help="don't read the show's podcast feed")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="track-curator", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="tracklists -> free downloads -> Beatport list")
    r.add_argument("requests", nargs="*", help='e.g. "[LUMBERJVCK\'s Deep Cuts, 1-20]"')
    r.add_argument("-f", "--file", help="file with one request per line")
    r.add_argument("--sc-link", metavar="URL",
                   help="the set's SoundCloud link, instead of searching for it, or a playlist of sets "
                        "(without a request, the run is named after it)")
    given = r.add_mutually_exclusive_group()
    given.add_argument("--setlist", metavar="FILE",
                       help="your own tracklist, one track per line (- reads stdin), instead of finding one "
                            "(without a request, the run is named after the file)")
    given.add_argument("--tracklist-url", help="use this 1001Tracklists page for the (single) request")
    r.add_argument("--base", default="~/TrackCurator", help="where run folders go (default ~/TrackCurator)")
    r.add_argument("--out", help="exact output folder")
    r.add_argument("--cart", action="store_true",
                   help="add Beatport matches to a cart named after the request, in a browser window")
    r.add_argument("--cart-name", help="name the Beatport cart yourself (default: the request, e.g. lumberjvcks_deep_cuts_18_18); "
                                       "with --per-episode, what the carts' names start with instead of the show's name")
    which = r.add_mutually_exclusive_group()
    which.add_argument("--default-cart", action="store_true",
                       help="press each track's buy button instead, which adds to your default cart")
    which.add_argument("--per-episode", action="store_true",
                       help="one cart per episode, named after the show and episode number (viper_radio_007); a "
                            "track several episodes play goes only in the first one's cart")
    r.add_argument("--browser", action="store_true", help="use a browser window when a site shows a bot check")
    r.add_argument("--no-download", action="store_true")
    r.add_argument("--no-beatport", action="store_true")
    r.add_argument("--no-1001", action="store_true")
    _feed_args(r)
    _likes_args(r)
    r.add_argument("--skip-layers", action="store_true", help="ignore w/ layered tracks")
    r.add_argument("--offline", action="store_true", help="only use cached pages")
    r.add_argument("--no-open", action="store_true", help="don't open the report when done")
    r.set_defaults(fn=cmd_run)

    t = sub.add_parser("tracklist", help="print the tracklist(s) only")
    t.add_argument("requests", nargs="*")
    t.add_argument("--sc-link", metavar="URL", help="the set's or playlist's SoundCloud link, instead of searching")
    t.add_argument("--browser", action="store_true", help="use a browser window when 1001Tracklists shows a bot check")
    t.add_argument("--no-1001", action="store_true", help="don't look on 1001Tracklists")
    _feed_args(t)
    _likes_args(t)
    t.add_argument("--offline", action="store_true", help="only use cached pages")
    t.set_defaults(fn=cmd_tracklist)

    c = sub.add_parser("cart", help="add a run's Beatport matches to its named cart")
    c.add_argument("result", help="path to a run's result.json")
    c.add_argument("--only", help="comma-separated Beatport track ids to add")
    c.add_argument("--cart-name", help="cart to fill (default: the one the run was named for); with --per-episode, "
                                       "what the carts' names start with instead of the show's name")
    which = c.add_mutually_exclusive_group()
    which.add_argument("--default-cart", action="store_true",
                       help="press each track's buy button instead, which adds to your default cart")
    which.add_argument("--per-episode", action=argparse.BooleanOptionalAction, default=None,
                       help="one cart per episode, named after the show and episode number (viper_radio_007); a "
                            "track several episodes play goes only in the first one's cart (default: as the run did)")
    c.set_defaults(fn=cmd_cart)

    lg = sub.add_parser("login", help="log in to Beatport once in the cart browser")
    lg.add_argument("--reset", action="store_true", help="forget the saved browser profile first")
    lg.set_defaults(fn=cmd_login)

    sb = sub.add_parser("setup-browser", help="download Playwright's Chromium (only needed without Google Chrome)")
    sb.set_defaults(fn=cmd_setup_browser)

    rp = sub.add_parser("report", help="rebuild a run's report.html from its result.json")
    rp.add_argument("result")
    rp.set_defaults(fn=cmd_report)

    g = sub.add_parser("gates", help="open a run's gated free downloads in your browser")
    g.add_argument("result")
    g.add_argument("--pause", action="store_true", help="wait for Enter between pages")
    g.set_defaults(fn=cmd_gates)

    a = p.parse_args(argv)
    try:
        sys.stdout.reconfigure(line_buffering=True)  # so a log file (nohup ... > log) shows each line at once
    except Exception:
        pass
    try:
        return a.fn(a)
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # keep the CLI readable; full trace with TRACK_CURATOR_DEBUG=1
        import os

        if os.environ.get("TRACK_CURATOR_DEBUG"):
            raise
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
