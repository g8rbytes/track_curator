# Track Curator

Turn DJ mixes into: a tracklist, every free download you can grab, and a Beatport cart for the rest.

```
track-curator run "[LUMBERJVCK's Deep Cuts, 1-20]" "[Dirtyphonics @ Rampage Open Air 2026]"
```

## Install (macOS)

One-time setup with [pipx](https://pipx.pypa.io), which gives the tool its own environment and puts
`track-curator` on your PATH in every terminal (no venv to activate):

```
brew install pipx && pipx ensurepath          # then open a new terminal
pipx install "git+https://github.com/g8rbytes/track_curator.git"
pipx inject track-curator playwright           # only for --cart / --browser
track-curator setup-browser                     # optional: bundled Chromium if Google Chrome isn't installed
```

Update to the latest version:

```
pipx reinstall track-curator
```

(`reinstall` always pulls the latest commit and keeps the injected Playwright; `pipx upgrade` can skip a
git install when the version number hasn't changed.)

Pin or roll back to a specific commit or tag:
`pipx install --force "git+https://github.com/g8rbytes/track_curator.git@<commit-or-tag>"`.

For hacking on the code instead: `python3 -m venv .venv && source .venv/bin/activate && pip install -e '.[browser,dev]'`.

## What a run does

1. **Find the upload on SoundCloud.** A series (`[Show, 1-20]`, `[Show, 3, 7, 9-11]`) is matched by
   show name, then the show's own account is walked so every episode number is found, not just
   the ones search ranks highly. A single set (`[Artist @ Event 2026]`) takes the best-matching long
   upload. A SoundCloud URL works too, and `--sc-link URL` next to a request uses that upload
   instead of searching for it. Without a request, the run and its cart are named after the upload.

   **A playlist is the list of mixes.** Give a SoundCloud playlist (`soundcloud.com/<user>/sets/<name>`)
   as `--sc-link` or on its own, and every upload in it is read under its exact title:

   ```
   track-curator run "[Viper Radio, 1-62]" --sc-link https://soundcloud.com/funkergreg/sets/viper-radio --cart
   track-curator run https://soundcloud.com/funkergreg/sets/viper-radio --cart    # every mix, cart viper_radio
   track-curator run "[Viper Radio, 1-62]" --sc-link https://soundcloud.com/funkergreg/sets/viper-radio --cart --per-episode
   track-curator tracklist --sc-link https://soundcloud.com/funkergreg/sets/viper-radio --no-1001  # check first
   ```

   With a range, the uploads whose titles carry those episode numbers are picked (both parts of a
   two-part episode; "Part 2" never counts as the episode number when the title has another one).
   When most titles have no number, the range counts positions in the playlist instead. The run's
   log lists the uploads it left out, and an episode number with no upload is looked up on
   1001Tracklists like a missing series episode. Without a range, every upload is read, in
   playlist order, and the run and cart are named after the playlist.
2. **Read "Behind this track".** A tracklist is taken from the description when it has a
   `Tracklist`/`Playlist`/`TL` header (fuzzy) or at least 3 numbered/timestamped `Artist - Title` lines.
   `w/` lines are kept as layered tracks; `ID - ID`, `ID`, `i.d`, `??`, `TBA` count as IDs. Cue times
   (`00:03:04`, `[1:02:03]`, `(03:04)`, at the start or end of a line) are moved into the report's
   **Time** column and are never part of a title or a search.

   **The show's podcast feed** comes next for an episode of a series or playlist whose upload has
   no tracklist (or more than 50% IDs): many radio shows list each episode's tracks in their
   podcast's episode notes. The feeds are found in Apple's podcast directory by the show's name
   (every podcast whose name carries every word of it, since an older podcast can have the same
   name), or given with `--feed URL`; `--no-feed` skips them. The episode is the feed item whose
   title carries the show's name and the episode number, so "Killerhertz presents: Viper Radio
   Episode 050" is Viper Radio #50, even when the playlist has no upload for it. When several items
   carry the number, the one titled most like the SoundCloud upload wins. When none does but two
   different items carry the number before it (last week's title copied without changing the
   number), the one clearly titled like the upload is taken, and the report says so. In the notes
   every `Artist - Title` line counts, numbered or not, except the episode title and intro (lines
   with the show's name), headings ("'In The Mix': Mollie Collins"), segment names ("MXTR - In The
   Mix") and sentences. The report says which podcast episode a tracklist came from.
3. **Fall back to 1001Tracklists** when there is still no tracklist or more than 50% of it is IDs.
   When several lists exist, the one with fewer IDs is the base and the others add anything it is
   missing; the report names every source used (`soundcloud + 1001tracklists`). When the podcast's
   notes gave the list, a 1001Tracklists page that an earlier run already fetched still adds what
   the notes leave out, but the site isn't asked again for it.
   The page is picked by name and episode number (dates in a page's name or address don't count
   as episode numbers). For an episode of a series or playlist whose title carries the show's name,
   the page must carry it too, so another show's "Episode 013" never wins. The site's own search is
   asked for the mix's title, then for "<show> <number>", then the web. 1001Tracklists often answers
   scripts with "Please wait, you will be forwarded" or a 401/403 refusal: that counts as a bot
   check, and with `--browser` the pages open in a real browser window instead, which usually gets
   through by itself. After the first refusal, a run stops sending plain requests there. Pages the
   browser fetched are cached like any other, so later runs don't need it.
4. **Free downloads.** Each identified track is looked up on SoundCloud (same matching rules as
   Beatport below; long uploads such as the mix itself are skipped):
   - SoundCloud's own download button enabled -> downloaded.
   - "Free download" link to Dropbox / Google Drive / a direct file -> downloaded.
   - Link to a gate (Hypeddit, ToneDen, Bandcamp name-your-price...) -> listed as **Free behind a
     gate**. `track-curator gates <run>/result.json` opens them in your browser to click through.
5. **Beatport.** Everything else is searched on Beatport by artist + title (+ remixer), and only
   the first 10 results are checked. Bootlegs (`(PIRAPUS BOOTLEG)`, `- DUPPY33 Boot`) are never
   searched: they are only ever free downloads, so without one they stay **Not found**. Beatport sometimes turns scripts away with a 403 bot check;
   with `--browser` the searches then go through the browser window instead (the first page is
   loaded, the rest are fetched from that tab in about a second each), and they are cached like
   any other page. After three failures in a row in the window, the run stops searching Beatport,
   so a check that needs a person doesn't cost minutes per track. A result is accepted only when it
   is the same recording:
   - the titles (without versions, features and tags) are at least 85% alike and their numbers agree;
   - at least one artist on the tracklist line is credited on it;
   - a remix/flip/bootleg/edit has its remixer on it, named in the mix name (preferred) or
     credited as an artist; a line with no version rejects other people's remixes and
     VIP/instrumental/live versions; VIP and instrumental must agree both ways.

   A Beatport link on the track's SoundCloud upload goes through the same checks. When several
   pass, Extended Mix beats Original Mix. The report shows the Beatport track that was picked
   and why, and for misses the closest result and why it was rejected.
6. **Cart.** `--cart` opens a browser window, lets you log in once, and finds your Beatport cart
   named after the request, creating it in Cart Preferences the first time. If Beatport still shows
   you logged out after that prompt, the step stops at once and says so: run `track-curator login`
   (it checks the login before saving it), then the cart step again.
   `"[LUMBERJVCK's Deep Cuts, 18-18]"` gives the cart `lumberjvcks_deep_cuts_18_18`. On each
   track's page it then clicks the down arrow next to the buy button and ticks that cart, the
   way you would. The buy button itself is never pressed and your default cart stays as it is.

   That list never shows which carts a track is in already, and clicking a cart the track is in
   takes it out. So the step goes by the cart data Beatport's own pages load (each cart's name
   and track ids, from `/v4/my/carts/<id>/`; nothing else Beatport sends is read): tracks a cart
   has already are left alone without opening their pages, a track counts as added only when
   Beatport answers the click with a saved item, and if a click ever takes a track out, it is
   put straight back. After each cart it checks the cart against that data and adds anything
   missing once more, then logs `Beatport has 12 of this cart's 12 tracks`. The log also says
   which other carts a track is in (`also in Main Cart`), names your other carts named like these
   ones, skips a cart whose name two of your carts share, and names any other cart whose count
   changed while filling. If the pages don't load that data, nothing is clicked.
   `track-curator cart <run>/result.json` redoes just this step for a finished run (`--only
   123,456` for some tracks) and updates that run's report.

   **One cart per episode.** With `--per-episode` (on `run` or `cart`), each episode gets its own
   cart, named after the show and episode number: `viper_radio_001` to `viper_radio_062`, or
   `vr_001` with `--cart-name vr`. Both parts of a two-part episode share one; an episode without a
   number is named after itself. Names stay within 20 characters, so Beatport's cart lists show
   them whole. You log in once for all of them, and a problem that would hit every cart (a lost
   login, a bot check) stops them all. The run remembers the choice, so a later `track-curator
   cart <run>/result.json` fills the same carts (`--no-per-episode` for one cart after all).

   Either way, every Beatport track goes in once: when two tracklist lines, spelled differently,
   matched the same Beatport track, only the first is added, and with `--per-episode` it goes in
   the cart of the first episode that plays it. The report shows which cart each track is in, and
   its checked total counts each Beatport track once.

**Already have the tracklist?** `--setlist FILE` takes your own list instead of steps 1 to 3: one
track per line as `Artist - Title`, numbered or not, with or without cue times or a `Tracklist`
header. Lines that don't read as a track are shown and skipped. `-` reads the list from stdin, so
`pbpaste | track-curator run "[My Set]" --setlist -` works straight from the clipboard. Without a
request, the run and its cart are named after the file. `--sc-link` can go with it: the report then
links the upload and, without a request, the run is named after it, but the tracks still come from
your list.

**Your SoundCloud likes.** `--sc-likes DATE` reads the tracks you liked on SoundCloud from that day
through today instead of a mix, and `--tags` keeps the ones of the genres you name. They then go
through steps 4 to 6 like a tracklist: free downloads first, everything else to Beatport and its cart.

```
track-curator run --sc-likes 2026-07-01 --tags "DnB, Drum and Bass, Drum & Bass" --sc-user soundcloud.com/<you> --browser --cart
track-curator tracklist --sc-likes 2026-07-01 --tags "DnB, Drum and Bass, Drum & Bass"   # check which likes count
```

- `--sc-user` is your profile link (or just the name in it). It is remembered in
  `~/.track-curator/config.json`, so later runs need only the date and the tags.
- The date can be `2026-07-01`, `7/1/2026`, `7/1` or `July 1`. A like counts on the day you made it
  where you are (SoundCloud keeps the time in UTC), so the range is in your own time zone.
- `--tags` takes a comma-separated list, with or without brackets (`"[DnB, Drum and Bass]"`), or the
  flag several times. A like counts when one tag matches its genre or one of its tags. Case, accents,
  hyphens and `#` don't matter; `&`, `and`, `n`, `'n'` and `+` are the same (`Drum'n'Bass`,
  `drum-n-bass`, `Drum&Bass`); a tag's words can sit inside a longer genre (`Drum & Bass` catches
  `Liquid Drum & Bass`, `DnB` catches `DnB/Jungle`); an abbreviation matches what it stands for, both
  ways (`DnB` and `D&B` catch `Drum & Bass`); and a long name may be one letter off (`Drum and Base`).
  Subgenres are their own names: add `Neurofunk` or `Jungle` to keep likes tagged only that way. The
  run's notes list the other genres you liked in that time, with counts, to show what was left out.
  Without `--tags`, every like counts.
- Mixes you liked (uploads over 20 minutes) are left out and named in the notes; `--sc-link` with one
  goes through its tracklist instead.
- A liked upload's title loses what isn't the track's name before it is looked up: premiere, clip and
  free-download tags, labels in square brackets and release names like `(Annual 2027 Sampler 2)` or
  `(Future Fire Vol.10)`. Versions like `[VIP]` or `- 5X Bootleg` stay.
- A like that is a free download on SoundCloud is downloaded or listed as free, like any free track. One
  that isn't is also looked for as a free upload elsewhere on SoundCloud (same matching rules), and its
  own buy link is tried on Beatport first. The report's **Time** column shows the day you liked it and
  its notes say which genre or tag made it count.
- The cart is named `sc-likes-<first tag>-<start>-<today>`: `sc-likes-DnB-2026-07-01-2026-12-11`
  (dates as YYYY-MM-DD; in the tag, `&` becomes `and` and spaces `_`). `--cart-name` picks another.
  Beatport's cart lists show it cut short (`sc-likes-DnB-2026-07...`), which is fine while it is the
  only cart starting that way.

Output goes to `~/TrackCurator/<date>-<name>/`: `report.html`, `tracks.csv`, `result.json`, `downloads/`.
The report ends with every free download in one list of links, for clicking through gates quickly.
`track-curator report <run>/result.json` rebuilds an older run's report with the current layout.

## Useful flags

| flag | effect |
|---|---|
| `--cart` | add the Beatport matches to a cart named after the request |
| `--cart-name NAME` | use this cart name instead (also on `track-curator cart`) |
| `--default-cart` | press each track's buy button instead, which adds to your default cart |
| `--per-episode` | one cart per episode, `viper_radio_001` and on (also on `track-curator cart`) |
| `--browser` | use a real browser window when 1001Tracklists or Beatport shows a bot check (if it asks for a click, do it once); one window serves both sites, and it is your Beatport cart profile, so don't run the cart step at the same time |
| `--feed URL`, `--no-feed` | read tracklists from this podcast feed (RSS) instead of looking the show's feed up, or not at all |
| `--sc-link URL` | use this SoundCloud upload instead of searching for the set, or a playlist of sets |
| `--setlist FILE` | use your own tracklist, one track per line (`-` reads stdin) |
| `--sc-likes DATE`, `--tags LIST`, `--sc-user PROFILE` | your SoundCloud likes from DATE through today, of the genres in LIST, instead of a mix |
| `--tracklist-url URL` | use this 1001Tracklists page instead of searching |
| `-f sets.txt` | one request per line |
| `--no-download`, `--no-beatport`, `--no-1001`, `--skip-layers` | skip a stage |
| `--offline` | only use cached pages (everything fetched is cached for 7 days in `~/.track-curator/cache`) |
| `track-curator tracklist "[...]"` | just print the tracklist (`--sc-link`, `--browser`, `--feed`, `--no-feed`, `--no-1001` and `--offline` work here too) |

## Known limits

- Site layouts change. The SoundCloud part uses the same API soundcloud.com itself uses; the
  1001Tracklists and Beatport parsers read page structure and are the likeliest to need a tweak.
- Beatport has no public cart API, so the cart step uses the website like you do. When it can't
  find something it saves the page's control labels and a screenshot in the run folder
  (`beatport-cart-page.*` for Cart Preferences, `beatport-track-page.*` for the cart list on
  track pages; labels only, no cookies), and it stops after two tracks if the cart list doesn't
  work. The page scripts are in `src/track_curator/beatport.py`; `tests/beatport_site` is a
  stand-in of those pages for testing them.
- That cart list cuts long names short (`lumberjvcks_deep_cut...`). When several of your carts
  start the same way, the tool tells them apart by their order and checks that the right cart's
  count went up; if it can't, it takes the track back out and stops. Deleting carts you've
  finished with avoids this.
- Download gates are opened for you to finish, not completed automatically.

Run the offline tests with `pip install -e '.[dev]' && pytest`.
