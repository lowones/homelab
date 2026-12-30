# rv-tv

Control service for the RV's LG webOS TV (QNED75B), run on the Mac mini (`neverland`).
FastAPI over Tailscale, bearer-token auth, a phone-friendly guest page, Wake-on-LAN.

## Layout
- `tvserver.py` the service (`python tvserver.py pair` to pair; `token add [--full]|allow|revoke|list|link`; see Guest role)
- `tv` command-line wrapper (`./tv status`, `./tv on`, `./tv input HDMI_1`)
- `install-tvserver.sh` venv, `tv.env`, launchd agent `com.lowone.tvserver` (prod, port 8780)
- `display/` the dashboard shown on the TV (`index.html`, `display.css`, `display.js`, `layout.json`, `widgets/*.js`)
- `run-dev.sh` dev instance on port 8781 (`bash run-dev.sh mock` = fake TV)
- `tests/smoke.sh` access-rule checks against a fake TV; `tests/mocktv.py` the fake TV
- `migrate-from-tvtest.sh` one-time move of prod from `~/dev/tvtest`

Never committed (see `.gitignore`): `tv.env`, `tv_key.txt`, `tokens.json`, `display.json`, `.venv`, `.run/`.
Treat the token and guest links like passwords.

## Dashboard on the TV
One tap on the control page (`/guest#<token>`, buttons only shown if your token may use them) runs
`POST /display/open`: wake the TV, switch it to `TV_MAC_INPUT` (HDMI_1), and open a fullscreen
browser window on the Mac pointed at `/display`. `POST /display/close` closes it again.
- Needs Google Chrome, Brave, Edge or Firefox on the Mac (kiosk mode). Set `TV_DISPLAY_BROWSER` in
  `tv.env` to pick one. The window uses its own profile in `.run/`, so your normal browser is untouched.
- The Mac must be logged in and unlocked, or the window cannot appear.
- Who may press it: admin only by default. Give a guest the button with
  `python tvserver.py token add NAME --display`.
- The page reads a short-lived token that exists only while the dashboard is open; it can read
  `/display/data` and nothing else. Restarting the service closes the dashboard.
- The caller never supplies a URL or command: the page and browser are fixed in the service.
- Preview from any device: open `/display#<admin token>`.
- Weather (Open-Meteo, no key) is cached 10 min and fetched by the Mac. Set the place with
  `./tv place "Moab, Utah"` or the box on the control page (admin). Default is Lansing, MI.
- Add a widget: drop `display/widgets/<id>.js` exporting `{init, render(el, data), tick(el)}` and
  list `{"id": "<id>", "span": N}` in `display/layout.json` (12-column grid). `data` is the JSON from
  `/display/data` (`tv`, `weather`, `now`); add fields there in `tvserver.py` for new data sources.
- **Weather follows the trip schedule** (optional). Share the sheet as "anyone with the link can
  view" and put the CSV export of each tab in `tv.env`, comma-separated:
  `TV_ITINERARY=https://docs.google.com/spreadsheets/d/<ID>/export?format=csv&gid=<GID>,...`
  (a path to a saved `.csv` also works). Today's city is the last one named on or before today
  (column 4; blank rows mean "still there"; ignored 14 days after the last dated row). Refetched every
  15 min (`TV_ITINERARY_REFRESH=<seconds>`, minimum 60). Setting a place by hand pins it;
  `./tv place auto` or "Follow schedule" goes back to the sheet.
  When the Mac's own fix is more than 50 km from today's sheet city but your newest network-test **Set location**
  (under 48 h old, `TV_SETLOC_MAX_AGE_H`) is within 50 km of it, the Set location is used as "here" (the location
  widget says "From your Set location") and test runs are tagged with it; no MOVE DAY. Tap Set location once per stop.
- **Reminder** (same trip tabs, nothing to configure): today's row can put a red "Reminder" card at the
  top right, cut off after three lines. Two columns fire it. **Column G (REMINDER):** shown unless the
  cell is only a date that is already past (`m/d/yyyy`, `m/d/yy` or `yyyy-mm-dd`; the year must be in
  the cell, so format the column to show it). Anything else in the cell shows: text, a date plus text,
  a bare `6/25`. **Column L (INFO):** any text there shows too, even when G is a past date. When both
  fire, G is the first line and INFO the second. **A date in G is looked up:** the row for that date in
  the trip tab for its year (the 2027 tab must be in `TV_ITINERARY`) is read, and if its city (column D)
  has text the card shows the city, with the date and the campground (column E) under it, in green when
  column H (terms confirmation) has any text and red when it does not (a check mark or `!` is added so
  the two do not rely on color). No row or no city: the date shows as plain text. Past dates stay hidden.
  Only today's row counts, so a reminder is written on
  the day it should appear, with one exception: **an earlier row whose G is only a date keeps showing** (red, with
  "since m/d" on the small line, oldest first, after today's own G) while that date is today or later, its row has
  a city, and its column H is still empty. It stops when H gets text, the G cell is cleared, or the date passes.
  Plain text, a date whose row has no city, and a date with no row are not carried. The 8:30 Away text repeats it. When the sheet cannot be fetched the last good copy keeps being used.
  Adding the next year's tab to `TV_ITINERARY` covers it.
- **Private trip sheet (service account):** to stop sharing the sheet by link, make a Google service account, share the
  sheet with its email as Viewer, put the downloaded JSON key somewhere only the mini can read it (for example
  `rv-tv/.run/google-sa.json`, mode 600, never in git or `tv.env`) and add `TV_GOOGLE_KEY=<that path>` to `tv.env`, then
  `bash install-tvserver.sh`. The server signs a short login with the key (using the Mac's `openssl`), gets a one-hour
  token, and sends it only to Google hosts when it reads the trip tabs and the campgrounds tab. Without `TV_GOOGLE_KEY`
  nothing changes. If Google refuses (sheet not shared with the account, key revoked) the dashboard keeps the last good
  copy and `itinerary_error` in `/display/state` says why. Tests: `tests/test_google_auth.py`.
- **Moon phase** at the right of the weather row (name, icon, percent lit). Worked out on the server
  from the date, so it needs no internet. `TV_MOON=off` hides it.
- **Open sheet** button: `TV_SHEET_URL=<sheet link>` in `tv.env` shows that page fullscreen on the Mac
  instead of the dashboard (same permission as the dashboard; `./tv sheet`). The kiosk browser has its
  own profile: sign in to Google there once (screen-share to the mini) if the sheet is not public.
  Quit with the "Close screen" button, or Cmd+Q on the Mac.
- CLI: `./tv display open|close|state`, `./tv sheet`, `./tv place "City, State"|auto`.

- **Map pins for post offices, libraries, Costco and Regal cinemas:** blue envelope, purple book, green cart, bright orange
  with a black star (Regal: `amenity=cinema` with a Regal brand or name, within `TV_POI_REGAL_MILES`, default 50). The server asks OpenStreetMap
  (Overpass) once for everything near the Mac (cached 24 h, last good answer kept when the link drops and saved in `.run/poi.json` for 30 days, so a restart during an Overpass outage still shows the pins); the map shows only the
  nearest `TV_POI_COUNT` (default 5) of each kind that are inside the picture, no labels. `TV_POI=off` hides them,
  `TV_OVERPASS_URL` takes one URL or a comma-separated list (default: overpass.openstreetmap.fr, then
  overpass-api.de); a server that fails or times out is skipped for the next one. Highways use the same
  list. `/display/data` has a `layer_errors` object saying why a layer is empty or stale. Needs internet;
  with none, the pins just don't appear.

## Remote BatBoard (`/board`)
- The dashboard, read-only, in a browser or in BatBelt (Tools > Remote BatBoard). Upright on a phone it stacks;
  sideways it keeps the TV layout. Drag, pinch or scroll the map for your own view; "TV view" follows the TV again.
- Who may read `/board/data`: a token with `display` or `display_data`, or, with no token, a device on the tailnet
  whose Tailscale login is allowed (`tailscale whois` on the caller). `TV_BOARD_LOGINS` (comma separated) lists the
  logins; empty = the login that owns this Mac. `TV_BOARD_TAILSCALE=off` turns the no-token way off.
- Every device signed in to an allowed login gets in, so keep that account to your own devices.
- Away from the RV: when BatBelt's last position (a check-in or park, in `.run/away.json`) is over
  `TV_BOARD_PHONE_MILES` (5) from the RV and under `TV_BOARD_PHONE_HOURS` (24) old, the board centres on it and marks it
  with a white star. Store and road pins are still fetched around the RV. The TV kiosk never gets the phone.

## BatCam: the matrix cameras site (service.low-ones.com), no password
- **BatCam > Matrix** (phone): opens /watch in the phone's own browser or BatBelt's RV TV tab, already signed in.
  /watch then has a "<- RV TV" link back to `/guest`. With the **TV** box ticked, **Matrix** wakes the TV if needed, switches it to the Mac and opens /watch
  in the Mac's Safari the same way (`POST /display/batcam?page=watch`); Top, Bottom, PAST, NEW (greyed out unless TV is
  ticked) act on that window. The Login button is gone (12-29); `page=login` still works on the server.
- How: with `TV_MATRIX_KEY` in `tv.env`, the server asks the site for a one-time code (`POST /handoff/new`,
  key in `Authorization`) and hands out `https://service.low-ones.com/handoff#<code>`: one use, 60 s, the code in
  the URL fragment so no log sees it. The site signs that browser in with remember-me for 30 days. Every tap gets a
  fresh code, so there is never a password to type, even after the 30 days.
- `POST /batcam/link` (needs `display`) returns `{"url": ...}` for the caller's own browser. Matrix with TV ticked uses the
  same handoff and, if the site does not answer, opens /watch plainly (Safari's saved login, the old way).
- No `TV_MATRIX_KEY`: Matrix says it is not set up; Matrix with TV ticked opens /watch plainly, as before.
- The key is made on low-ones (matrix_low-ones `users_admin.py handoff-add`, see its RUNBOOK "Handoff login"),
  piped straight into `tv.env`, never printed. Rotate: run handoff-add again, replace the line, restart.
  Revoke: `handoff-delete` there. Tests: `tests/test_matrix.py` (a stand-in for the site).

## Canny cameras (live video on the TV)
Phone menu: **BatCam > Canny (live)** has one button per camera (Driveway, Coop, Barn, Lean-To, RV,
BatCave) and **All cameras** (a 2-wide grid). A camera opens fullscreen in Safari on the Mac; Home /
Close screen / Show dashboard remove it. BatCave shows as "not connected" until it is on the LAN.
- Video comes from **go2rtc on oracle** (house LAN). It asks each camera over ONVIF for its current
  stream address (the cameras rotate it every few minutes), so nothing is hardcoded. Config example:
  `cams/go2rtc.yaml.example`. Streams are `NAME` (full size, single view) and `NAME_sub` (640x360, grid).
- The Mac reaches it through an ssh tunnel (`ssh -N -L 1984:127.0.0.1:1984 oracle-r`, kept up by the launchd
  agent below), so go2rtc is `http://localhost:1984` on the Mac. `TV_GO2RTC_URL` overrides that.
- `TV_CAMS_LIVE=driveway,coop` in `tv.env` lists the cameras that are set up in go2rtc (default
  `driveway`); the rest show "not connected". The page shows a red banner when the tunnel is down.
- Endpoints: `POST /display/cams?cam=driveway|coop|barn|leanto|rv|batcave|all` (`display` permission),
  `GET /display/cams?src=...` (the page itself, no secrets).

**PiCam** (phone menu: BatCam > PiCam): one still photo from a Pi's own camera, shown on the phone (not on the TV).
- The server runs `rpicam-still` on the Pi over ssh and returns the JPEG at the sensor's full size (Camera Module 3:
  4608x2592). Tap the picture for a new one. One shot at a time per Pi; a shot takes about 10 s on a Zero 2 W.
- `TV_PICAMS="id|Label|ssh target"` in `tv.env`, comma separated (default: the Pi Zero `bathub-6ff4` and the Pi 5 `bathub-9e70`, both at `lowone@NAME.local`).
  The server's user must reach the target with a key and no prompt. `TV_PICAM_CMD` and `TV_PICAM_TIMEOUT` (45 s) tune the shot.
- Endpoint: `GET /display/picam/{id}/photo` (`display` permission); a failure is a 502 with a plain reason.

Keeping it running (survives reboots and drops):
- **oracle:** go2rtc is a systemd service installed by Ansible: `cd ansible/cams && ansible-playbook cams.yml -K`
  (see `ansible/cams/README.md`; cameras and their logins are configured there, not in this folder).
- **mini:** `bash install-cams-tunnel.sh` installs a launchd agent that holds the ssh tunnel to oracle
  (`TV_CAMS_SSH_HOST`, default `oracle-r`), starts it at login and reconnects within about 15 s.
  `--print` shows the plist, `--remove` takes it out. Log: `.run/camtunnel.log`.

## Network test for video calls (`nettest.py`)
`python3 nettest.py` (or `./tv nettest`) runs a 10-minute test from the machine it is on and writes a
report with a graph per target plus health numbers (call-quality score, round trip, jitter, loss, longest
dropout, a verdict of Good / Marginal / Poor). Standard library only. Runs live in `.run/nettest/<date-time>/`
(`result.json`, `report.html`, `raw/` = what ping and iperf3 printed). `python3 nettest.py report [DIR]` redraws a
report, `latest` prints the newest folder, `--duration 60` shortens the test, Ctrl-C stops early and still saves.
- **Ping** (1/s) to every target, **TCP connect timing** (1/s) to Meet, Zoom and Teams (they ignore ping), and
  **iperf3 UDP** (3 Mbit/s both ways, what an HD call sends) to servers listed in `TV_NETTEST_IPERF`.
- The iperf3 server is the `iperf3` container on low-ones (`../iperf/README.md`), signed in with
  `TV_NETTEST_IPERF_USER`, `_PASSWORD` and `_PUBKEY` in tv.env. It replaced oracle on 2026-12-30: oracle is
  the home machine in Michigan behind the house's own internet line, so its trouble read as RV trouble.
  Without iperf3 the test still runs on ping and TCP and says so.
- **Far vs near:** iperf3 servers are far away (Detroit), so their delay is shown but does not count; delay is
  judged on Cloudflare, Google, Meet, Zoom and Teams. Good = slowest 5% of round trips up to 250 ms, Marginal
  up to 400 ms (ITU G.114: about 150 ms one way is fine for a call). `TV_NETTEST_NEAR=name` makes an iperf3
  server count as near.
- **Speed check** after the test: download, then upload, 8 s each with 4 connections, from Cloudflare's speed
  servers (low-ones itself only manages ~13 Mbit/s, too slow to measure the line). About 250 MB. A note says
  when upload is too low for one HD call (3 Mbit/s) or for two. `--no-speed` or `TV_NETTEST_SPEED=off` skips it.
- The verdict carries a "Why:" line naming what decided it (the delay and loss numbers, or the dropout and when).
- Config in `tv.env`: `TV_NETTEST_IPERF=lowones=service.low-ones.com`, `TV_NETTEST_PING`, `TV_NETTEST_TCP`,
  `TV_NETTEST_SECONDS`, `TV_NETTEST_KBPS` (formats at the top of `nettest.py`; flags override).
- How the verdict is decided is printed at the bottom of every report. Thresholds are constants at the top of
  `nettest.py` (`GOOD`, `MARGINAL`, `OUTAGE_*`). When most targets drop the same second, the report blames the
  link (dish, Wi-Fi); when only one does, it blames that path.
- **Place and time log:** every run records when it ran and where, from the mini's own location fix (the same
  `.run/location.raw` the phone menu uses; only used if under 6 hours old, otherwise the run is logged with no
  place and says so). `result.json` has `place` and `geo` (lat, lon to 4 places, accuracy in m). One line per run
  also goes to `.run/nettest/history.jsonl` (verdict, score, numbers, and the run as 10-second points), and older
  runs are added the first time it syncs. `python3 nettest.py history` lists them.
- **Compare runs:** `python3 nettest.py compare` writes `.run/nettest/compare.html` (`--out FILE` to put it
  elsewhere). One line per run on one graph, x = time since that run started, y = round trip (median, with the
  95th as a band when three or fewer runs are drawn), jitter or packets lost. Tick runs in the table to add them
  (up to 8, one colour each), click headings to sort, "Show short runs" lists runs under 5 minutes (hidden and not
  drawn by default; the 60 s test run is one). It warns when the drawn runs did not test the same targets, since
  that makes a difference look like a place effect. Each row has a map link from its coordinates.
- A target is only called weaker than the rest when at least 3 pings were lost (`MIN_LOST`); 1 lost ping in 60 is
  1.7 % but is not evidence of a bad path.
- **Jitter** comes from the iperf3 UDP stream when there is one. A target without its own UDP stream (Cloudflare,
  Meet, ...) uses the link's UDP jitter, marked "link udp" in the table. With no UDP at all it is the typical
  (median) second-to-second change of the ping or TCP time, and that can cost a target one level, never two: a
  single stalled second used to read as 60 ms of jitter and a Poor verdict.
- **Rescore:** `python3 nettest.py rescore [DIR...]` judges saved runs again under the current rules (default all):
  verdicts, jitter and the explanatory notes change, the measurements do not. The first `result.json` is kept as
  `result.orig.json`; reports and `history.jsonl` are redrawn.
- **From the phone menu:** the BatCam button is now BatCam | Tools (both need the `display` permission). Tools >
  Network test has Start 10 min, Quick 1 min and Stop, a progress bar while it runs, then the verdict, score and
  numbers of the last run, **Full report** (the report page with its graphs) and **Compare places**. The server
  starts `nettest.py` in the background (one test at a time; output in `.run/nettest/last.log`) with `/opt/homebrew/bin`
  added to its PATH, since launchd's PATH has no `iperf3`. Endpoints, all `display`: `POST /tools/nettest/start?seconds=`,
  `POST /tools/nettest/stop`, `GET /tools/nettest/status`, `GET /tools/nettest/report?run=latest|<id>`,
  `GET /tools/nettest/compare`. Reports hold the RV's coordinates, so they are only served to a valid token and shown
  in a sandboxed frame. After pulling: `bash install-tvserver.sh` to restart the service.
- Checks: `python3 tests/test_nettest.py` (about 40 s; uses stand-in `tests/fakeping.py` and `fakeiperf.py`, and a
  real iperf3 over loopback when one is installed; the fixtures in `tests/fixtures/` are real iperf3 3.22 output).

## Offline stop log and Prep for move
- **Stop log that survives no signal.** The phone's `Car Parked` / `Car Driving` shortcuts no longer call the mini
  directly: each event is saved as a small file on the phone (`park|2026-10-24T14:03:11-07:00|45.93|-123.96`), and an
  `Upload Stops` shortcut posts the files to `POST /display/stop` whenever it has a connection and deletes each one only
  when the reply has `"ok": true`. A failed upload leaves the file for the next try. Step by step: `PHONE-SHORTCUTS.md`.
- **Events carry their own time (`at`).** A stay is measured from the park time to the drive time, however late the
  upload arrives. The body may be JSON (one object or a list) or plain `event|time|lat|lon` lines, with any content
  type; the old query form (`?event=park&lat=&lon=`, optional `&at=`) still works. Events are applied in time order,
  a re-sent event is acknowledged as a `duplicate`, one older than the newest applied is `skipped`, and unusable data is
  `dropped` with a reason. All three answer `"ok": true` so the phone stops resending them. A body that is not JSON or
  lines answers 400 (no `ok`): the phone keeps the file and Tools shows the problem. The stay rule (`TV_STOP_MINUTES`, default 90),
  the 36 h rule and "parked within 300 m of the RV is ignored" all use event time.
- **Pins: every visit is kept, the map merges.** `.run/stops.json` keeps each stay (up to 20000), never overwritten. The
  server merges visits within `TV_STOP_MERGE_M` (default 300 m) into one pin when the map asks, showing the newest visit,
  the longest stay and a visit count, so the radius can change without losing anything. Tools > stops status shows
  visits (`stops`) and merged pins (`pins`).
- **Where the Mac was, not where it is.** `locationagent.sh` also appends each fix to `.run/location_history.log`
  (`epoch|lat|lon|accuracy`, about two weeks). A park is compared with the Mac's fix nearest its time (within 45 min).
  With no such fix, an event under 3 h old falls back to the current fix and an older one counts as not at the RV
  (the tent pin outranks a white stop pin at a campground anyway).
- **Tools shows the log:** `GET /tools/stops/status` (`display`): last upload, newest event, car parked since, last problem.
- **Tools > Prep for move** (two taps) makes the Mac safe for a power cut, with the Mac still running. The server texts
  your friend the usual destination message (once a day per destination, `TV_TEXT_MODE` applies), turns the TV off and
  closes the dashboard, then starts `prepmove.py` as its own one-shot launchd job (`com.lowone.prepmove`, so it outlives
  the service it stops). That stops the `com.lowone.camtunnel`, `tvlocation` and `tvserver` agents (`launchctl bootout`: this
  session only, they load again at the next login), quits every app with a window or menu-bar icon except Finder,
  Tailscale and system UI (polite quit, then SIGTERM, never SIGKILL), texts `TV_TEXT_SELF` "ready" with the apps that
  would not quit and the Apple Maps driving link to the next stop, quits Messages last, and runs `sync`. The reverse
  tunnel daemon, Tailscale and sshd stay up. The phone page goes quiet when the service stops; the text is the answer.
  `Test the prep (changes nothing)` does the listing only and shows the result on the Tools page.
- **Settings in `tv.env`:** `TV_TEXT_SELF=+1...` (who gets the ready text; comma-separated), `TV_PREP_KEEP=App One, App Two`
  (more apps to leave open), `TV_PREPMOVE=off` (switch it off; `run-dev.sh` does).
- **By hand:** `./tv prepmove --dry-run` lists what it would quit and stop. `./tv prepmove --resume` loads the three
  agents again (for when you prepped and then did not cut the power; it needs ssh, since the phone page is gone). A real
  run is only started from the phone, because it would quit the terminal you type in. Report: `.run/prepmove-report.json`,
  log: `.run/prepmove.log`.
- **Set location (sites).** `nettest.py site set "Name"` saves the Mac's position (or `--lat/--lon`) as a named site and tags
  the runs since the previous Set location: those whose own position is within `TV_SITE_MATCH_M` (500 m) of it, and those
  whose position was a stale fix (over 30 min old). Runs somewhere else, with no position, or already on another site are
  left alone and listed (`--run ID` tags exactly the runs you name; `--backfill` offers every saved run, for old history). Each saved site is remembered: a later run on a fresh fix within 500 m of one is tagged by itself
  (`.run/sites.json`, `site` in `history.jsonl` and each `result.json`; Compare shows the name). The server offers it to the
  phone as `GET /tools/site/candidates` (the Mac's fix, the car's park spots within `TV_SITE_PARK_RANGE_M` of it, saved sites,
  today's sheet campground), `GET /tools/site/preview?lat=&lon=` and `POST /tools/site/set` (all `display`). Every
  "car parked" is now kept in `stops.json` (`parks`, last 300) even when it is at the RV and ignored as a stop.
  On the phone: Tools > Network test > **Set location** opens a satellite map with the car's park spots near the Mac
  (numbered, with times), the Mac's own pin and saved sites; tap a pin or row (or tap empty map to drop your own pin),
  check the name (today's sheet campground is offered), untick any test that should not be tagged, Save.
  **Compare** (`./tv nettest compare`, Tools > Compare places) has a **Sites** table: per saved site, the runs of the last
  `TV_SITE_WINDOW_DAYS` (30) days that were 5 minutes or longer, with the mean and range and spread of loss, longest dropout,
  round trip, 95th, jitter and score, the verdict counts, and a tick box that draws the site's average run (each 10 s bin
  averaged over its runs) on the graph. `compare --days N` (or `/tools/nettest/compare?days=N`) changes the window.
  Checks: `python3 tests/test_sites.py`.
- Checks: `python3 tests/test_stops_batch.py` and `python3 tests/test_prepmove.py` (no network; stand-in osascript,
  launchctl and apps). They are not part of `smoke.sh`.

## Starlink UPS (`nut.py`, `upswatch.py`)
The CyberPower GX1500U behind Starlink talks USB to an ESP32-S3 running
[esp32-nut](https://github.com/maverick1982/esp32-nut), which serves NUT on `starlink-ups.lan:3493` (UPS `ups`; the
Starlink router resolves DHCP names as `<name>.lan`). tv.env: `TV_UPS_HOST`, and `TV_UPS_USER` / `TV_UPS_PASSWORD` =
the bridge's NUT Server login (needed only for commands; reads need none).
- tvserver reads it every 10 s: BatBoard's bottom row shows `Starlink UPS 100%`, an amber badge on battery, red when low.
- Pushes to every registered phone: "Park power lost" after `TV_UPS_PUSH_AFTER` (60) s on battery, "Starlink UPS low"
  at `TV_UPS_LOW_RUNTIME` (600) s left, "Power back" when it returns (only after a "lost").
- Bridge down: "Starlink UPS not reporting" after `TV_UPS_STALE_PUSH` (600) s without a reading, "reporting again" when
  it answers (quiet while the move power-down is armed). `ERR DATA-STALE` means the ESP32 lost the UPS: press RST.
  Its own USB recovery restarts itself after 0, 1, 5 and 15 min, then gives up; a web UI restart does not reset
  that count, only RST (power-on) or a UPS that reappears does.
- Bridge log: tvserver listens on UDP `TV_UPS_LOG_PORT` (5514, 0 = off) on every interface (the bridge is on the
  Starlink LAN, not Tailscale) and keeps only lines from the bridge's address in the open stay's `bridge.log` (below; 40 MB, one
  `.1` copy). The `[DIAG] UPS Info` line it repeats every 5 s is kept only when the reading changes; its per-minute
  memory lines (`[DIAG] Stack free`, `[DIAG] Heap`) once an hour. Check/Debug > UPS bridge log shows the last 40. Bridge web UI > System Logs > syslog: server =
  neverland's Starlink IP (no `.lan` name for it, so it breaks if that address changes), port 5514, RFC 3164.
- Stays: `.run/ups-stays/<start>/` holds one RV stay: `meta.json` (start, end, place), `readings.csv` (one UPS reading
  a minute: status, pedestal volts, load %, Starlink watts, charge, runtime, battery volts), `events.jsonl` (park power
  lost/back, bridge silent/back, battery tests) and `bridge.log`. A real Prep for move closes the stay and opens the
  next (a second prep within 6 h keeps the same stay); the closed stay's files are gzipped and the newest 12 closed
  stays are kept. The place is read 3 h into the stay. The first stay took the old `.run/ups-bridge.log`.
  Check/Debug > UPS stay report: this stay so far (outages, pedestal volts, Starlink draw, battery tests, bridge gaps,
  a line per day) and buttons for earlier stays (`GET /ups/stays[?id=]`). Battery-test and move power-down time on
  battery is not counted as an outage.
- Move power-down: a real Prep for move arms `upswatch.py` (one-shot launchd job `com.lowone.upswatch`, outlives
  tvserver). It sets the UPS's off delay (`TV_UPS_DELAY_OFF`, default 1, in **minutes** on this UPS); once the UPS has
  been on battery `TV_UPS_MOVE_TRIGGER` (30) s (the pedestal breaker is cut) it sends `shutdown.stayoff`: Starlink goes
  dark about 1.5 min after the breaker is cut and **stays off, also on shore power, until the UPS power button is
  pressed** at the next site. Expires after `TV_UPS_ARM_HOURS` (24); `prepmove.py --resume` cancels it. Check/Debug has
  Arm / Cancel UPS power-down, for a test (arm, unplug the UPS from the wall, plug back in, press the power button).
  Tested 2026-12-16 (GX1500U, esp32-nut 1.19.0): the delays count minutes (20 gave 20 min, 1 gave 63 s);
  `shutdown.return` switches the outlets back on when its start delay ends, on battery, so it is not used;
  `shutdown.stop` cancels a pending countdown (plugging back in does not); the ESP32 rejoins Wi-Fi by itself.
  On the first real move (2026-12-16) a reply that stalled half-way ended the watcher and Starlink ran the battery flat;
  now any error is a missed reading, and launchd restarts the watcher if it dies (the plan file stays until it is done).
  State: `.run/upswatch.json`, log `.run/upswatch.log`.
- Pedestal voltage: BatBoard shows `park 118 V` (amber outside `TV_UPS_VOLT_LOW`-`TV_UPS_VOLT_HIGH`, 108-130 V). Push
  after 2 min out of range, and "normal again" after 5 min back in range. Not checked while on battery.
- Monthly quick battery test at `TV_UPS_TEST_AT` (14:15, until 18:00) every `TV_UPS_TEST_DAYS` (30), only on park power,
  95 %+ charged and not armed for a move. Its seconds on battery send no pushes. The result is read 2 min later; a push
  only when it did not pass. Check/Debug > Test UPS battery runs one now. State: `.run/ups_test.json`.
- Tools > UPS beeper toggles the UPS alarm (beeper.enable / beeper.disable); off stays off until turned on.

## TV address drift (`fixip.py`)
The TV's IP is a Starlink DHCP lease and has moved twice (2026-10-28, 2026-11-03). Wake-on-LAN goes by MAC, so Power on
(and BatBoard) still work, but status, volume and Power off connect by IP and time out. Symptom: the TV wakes and the
dashboard shows, then the phone's off button and the volume keys fail, and the log repeats `cannot reach TV at <ip>:3001`.
- **Phone:** Tools > **Check TV address**. **Mini:** `./tv fixip` (`./tv fixip --check` only reports). Both call
  `POST /tools/fixip[?apply=0]`.
- What it does: (1) is the TV at `TV_IP`? (port 3001 answers, or the ARP table shows the TV's MAC there); (2) if not, it
  sends one tiny UDP packet to every address on the Mac's own private network (read from `ifconfig`, never wider than a /22;
  a bigger network is cut to the /24 around the Mac) so the Mac asks who has each one (ARP), twice, and looks for `TV_MAC`
  in the ARP table; (3) when the MAC is at another address it switches `TV_IP` in the running server at once (no restart,
  safe during a call) and rewrites only the `TV_IP` line of `tv.env`, in place, keeping the file mode and every other byte.
  No copy of `tv.env` is made (it holds the tokens); `.run/fixip.log` gets one line per fix.
- The MAC is the identity. Port 3001 only tells which address is awake, so a TV in standby at its new address is still found
  (the message then says to press Power on). A MAC at two addresses with nothing to tell them apart is reported as
  ambiguous and nothing is changed. It never wakes the TV.
- Results (`result` in the JSON): `ok`, `fixed`, `found` (check only), `not_found` (TV off, updating, or on another Wi-Fi: look
  at the TV itself: standby light, update, Wi-Fi), `ambiguous`, `error` (TV_MAC is not a MAC address).
- Permission: `status`, which every default token has (admin, guest, `--display`); the car-phone `--stops` token cannot.
  The button sits on the Tools page, which needs `display`. To be tightened when the tokens are reorganised.
- The real fix is a DHCP reservation for the TV's MAC in the Starlink router; this tool is the safety net.
- Checks: `python3 tests/test_fixip.py` (no network; stand-in ARP/ifconfig), plus three lines in `smoke.sh`.

## Lights (`lights.py`, Shelly 1 Gen4 relays)
The RV lights are switched by Shelly 1 Gen4 relays, listed in `tv.env` as `RV_LIGHTS=name=host,...` in the order the phone
shows them, e.g. `RV_LIGHTS=bedroom=shelly1g4-e83dc1a4c394.local` (mDNS name, like the plug). Adding a light is one more
`name=host` and a restart; nothing else changes.
- **Phone:** home > **Bedroom** (above TV apps) and Tools > **Lights** (one button per light). A tap toggles; the button is
  yellow when on and reads "not answering" when the relay does not answer. The status line ends "bedroom light on".
  **BatBoard:** the TV strip shows each light with a dot.
- API: `GET /lights` and the `lights` list in `GET /status` (permission `status`); `POST /lights/{name}/{on|off|toggle}`
  (permission `power_off`, the same as the TV plug). 404 unknown name, 503 the relay did not answer. Each switch is logged.
- **Check lights** (Check/Debug; `GET /tools/lights`, `status`): read-only state, wall switch mode and contact, who switched it
  last, Wi-Fi, firmware, password, with warnings (follow mode out of step with the wall, timers, weak signal, hot).
- Relay settings (set 2026-11-21): input mode `flip` (any flip of the wall switch toggles the light, so the wall and the
  phone never fight), `initial_state` `restore_last` (flip mode does not allow `match_input`), no timers, no auth.

## Check cameras (Check/Debug; `GET /tools/cams`, permission `status`)
Asks go2rtc for one frame of each `TV_CAMS_LIVE` camera's `_sub` stream. A 200 with an empty body means no video; on
2026-11-15 that was ONVIF switched off in the camera app (turn it back on there before suspecting go2rtc).

## Power cycle TV (`powercycle.py`, Shelly plug)
When the TV stops answering (frozen webOS, stuck standby) the only fix is cutting its power. The TV is plugged into a Shelly
Plug US Gen4 (`SHELLY_PLUG_HOST` in `tv.env`, the plug's mDNS name `shellyplugusg4-<mac>.local`; its IP changes with the
Starlink lease, the name follows it). The plug's local API needs no hub, cloud account or Matter.
- **Phone:** Tools > **Power cycle TV** (tap twice: the first tap arms it for 15 s). **Mini:** `./tv powercycle`. Both call
  `POST /tools/powercycle`. It takes 1 to 3 minutes and the request stays open until it is done.
- What it does: (1) reads the plug (`Switch.GetStatus`); if the plug does not answer it stops and nothing is changed;
  (2) `Switch.Set?on=false&toggle_after=10`: power off now and the plug itself switches back on after 10 s, even if the
  connection drops. If the plug was already off it is turned on instead; (3) waits 12 s, then sends wake packets and waits up
  to 120 s for the TV to answer; (4) if it does not, runs Check TV address once and waits 45 s more; (5) when the TV
  answers it switches to `TV_MAC_INPUT` (HDMI_1).
- Results (`result` in the JSON): `ok`, `tv_not_back` (look at the TV itself), `plug_unreachable` (nothing was changed).
  Errors: 400 no `SHELLY_PLUG_HOST`, 409 already running, 429 within 5 minutes of the last cycle. `.run/powercycle.log` gets
  one line per cycle with how long the TV took to answer.
- Permission: `power_off`, the same as the Power off button. It runs only on a tap, never by itself. Do not use it during a
  webOS update (a power cut mid-update can hurt the TV): if the TV was updating, wait.
- Plug settings (set 2026-11-11): `initial_state` on (it comes back on after a power failure), auto-on and auto-off off, LED
  off (`PLUGS_UI.SetConfig` `leds.mode` `off`), no auth yet (anyone on the RV network can switch it), firmware 1.7.99: do not
  update it on a travel day.
- **Check TV plug** (Tools, or `./tv plug`; `GET /tools/plug`, permission `status`): read-only. Shows whether the plug
  answers, on/off, watts (the TV draws about 90 W when on, so 0 W means the TV is off or not on this plug), volts,
  temperature, Wi-Fi signal, firmware, `initial_state`, the auto timers, whether a password is set, the last power cycle
  and how long until the next is allowed. Warns when the plug is off, `initial_state` is not `on`, auto-off is on, the
  signal is weak or the plug is hot. Changes nothing.
- Checks: `python3 tests/test_powercycle.py` (stand-in plug, no network), plus five lines in `smoke.sh`.

## Remote and YouTube search (`/remote/{key}`, `/screen/{state}`, `/youtube/search`)
- Needs the pairing of 2026-12-29 (the wide `PERMS` list). An older `tv_key.txt` was paired with fewer permissions:
  the TV refuses these calls until `python tvserver.py pair` is run again (accept the prompt on the TV).
- **Remote** (TV apps, permission `remote`, not a default guest action): arrows, OK, TV Back, TV Home
  (sent over the TV's button socket, `getPointerInputSocket`), Play, Pause (`media.controls`), Screen off/on
  (`turnOffScreen`: the sound keeps playing; any remote press turns the screen back on).
  Give it to a token without a new link: `python tvserver.py token allow NAME remote`; new tokens: `token add NAME --remote`.
- **YouTube search** (TV apps: the field's button says YouTube; empty field = just open YouTube; permission `app`): closes YouTube, waits 3 s, opens it on
  `https://www.youtube.com/tv#/search?q=...`. YouTube ignores the link while it is running; `/results?search_query=`
  hangs on the logo (both tested 2026-12-29). Netflix and Prime Video: no search. Their links (web search URL; Netflix's
  `m=...&source_type=4`; also sent while running) all end on the profile screen or home, never on results (tested 2026-12-29).
- Not offered: typing (`ime/insertText` gets no answer in YouTube, which draws its own keyboard), firmware version (refused
  even with `READ_UPDATE_INFO`), channels (none scanned), sound output switch (waiting for a soundbar; the TV switches
  outputs but will not list them), message pop-ups (work, `createToast`; not wanted).

## Message on the TV (`POST /message`, `GET /message`, permission `message`)
- TV apps > **Message on the TV**: a text (up to 200 characters) and how they answer: no answer (a pop-up with OK),
  Yes / No, or 2 to 4 own choices (up to 20 characters each). A new message replaces one still waiting.
- The pop-up (`createAlert`) stays until a button is pressed. A button can only run something on the TV, so each choice
  opens a different rarely used app (`MESSAGE_MARKERS`: Media Player, Memory Care, Sports, LG Gallery+). A second TV
  connection watches the foreground app, takes the answer from the marker that opened, puts the app back that was on
  (YouTube and Netflix start again at home) and pushes "TV answer: ..." to the sender's phones only. No answer in 10 min:
  the pop-up is closed. Tested 2026-12-29: 4 buttons fit, "Three" opened Sports.
- `token allow NAME message`.

## HTTPS through Tailscale Serve (`TV_LOCAL_PORT`)
- `https://neverland.tail5518a4.ts.net` (tailnet only; HTTPS certificates enabled in the Tailscale admin, DNS page,
  2026-12-29) -> `tailscale serve --bg http://127.0.0.1:8781` -> the server's second listener, `TV_LOCAL_PORT=8781`.
  On macOS Serve reaches only 127.0.0.1 (a 100.x backend gives 502), hence the second listener.
- uvicorn believes X-Forwarded-For / -Proto from 127.0.0.1 only (set in code, not from the environment), so through
  Serve `request.client` is the real tailnet device (`/board` whois) and links are built with https. The main
  listener (`TV_BIND`, the Tailscale IP, plain http on 8780) is unchanged and ignores those headers.
- `TV_BASE_URL=https://neverland.tail5518a4.ts.net` makes `token add` / `token link` print https links.
- Undo: `tailscale serve reset`; old http links keep working throughout.

## Guest role and permissions (2026-12-29)
- `token add NAME` = a **guest**: power, volume, mute, TV apps + YouTube search, Remote, BatBoard on the TV (and Close
  screen), Bedroom light, Tools > Network test, Lights, UPS beeper, Power cycle TV. Not: Mac screen (input), SNOW,
  BatCam, Message, Away, Check/Debug, Prep for move, Set location, Remote BatBoard. `/status` leaves out the Away state,
  and a guest opening BatBoard does not copy or text the move-day destination.
- `token add NAME --full` = the owner's links: the guest set + `input message display site away debug`. Add `--location`
  for BatBelt / GoatOverlord (stops, "RV is here", push).
- Permissions: `board` (BatBoard open/width/close), `tools` (Tools page), `nettest`, `site` (Set location), `lights`,
  `away` (read and set), `powercycle`, `ups_beeper`, `debug` (Check/Debug: TV address, plug, lights, cameras, UPS logs,
  push list), `display` (SNOW, BatCam, Prep for move, UPS arm/test, push test, remote board, stop log). `power_off` is
  now the TV only.
- `token allow NAME A B C` adds several at once, same link.
- Guests still reach the server over Tailscale only (it listens on the Tailscale IP and 127.0.0.1).

## Workflow
1. `git switch -c my-feature`
2. Edit, then `bash tests/smoke.sh` (must print ALL PASSED)
3. `bash run-dev.sh mock` to click through the guest page against the fake TV, or
   `bash run-dev.sh` to try it on the real TV (dev token printed at start)
4. Merge, then on the mini: `git pull && launchctl kickstart -k gui/$(id -u)/com.lowone.tvserver`
5. Release: `git tag rv-tv-vN`. Roll back: `git checkout rv-tv-vN -- rv-tv && kickstart` as above.

## Facts
TV `192.168.1.201` in a fresh `tv.env` (a DHCP lease, not reserved: it drifts, see "TV address drift"), MAC `ec:31:11:a2:e5:16`. HDMI_1 = the mini.
Mini `pmset displaysleep` must be 0 or the TV loses signal and powers itself off.
Guests: On/Off, Netflix, Prime, YouTube, Mac input, volume (see `GUEST_*` in `tvserver.py`); the dashboard button is opt-in.
The mini runs the macOS Command Line Tools Python 3.9: keep the code 3.9-compatible.

## Gotchas
- Re-running `install-tvserver.sh` restarts the service (a few seconds of downtime). It waits for the
  old copy to unload before loading the new one; if launchd still refuses, run it in Terminal on
  the Mac itself, not over SSH (the per-user launchd domain needs a desktop login).
- Verified 2026-10-15: after `sudo reboot` the service answers `./tv status` within about a minute
  with no one touching the Mac (Local Network approval persists).
- Release tags: `rv-tv-v1` = guest tokens + guest page, repo layout.
