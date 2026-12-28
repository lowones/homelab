# party: "Who Are You?" Christmas party game

party.low-ones.com. FastAPI + SQLite container `party_app` on the low-ones VPS, 127.0.0.1:8693 behind Caddy.

## The game
- Guests scan the join QR, enter their real name, pick a movie from `data/movies.json` (122 movies, the 2 main characters of each, with a blurb).
- Posters: `web/posters/<movie id>.jpg`, shown in the movie list, on the guest cards and on the reveal. Made by
  `python3 tools/fetch_posters.py` (from Wikipedia; skips movies that have one; `--force` redoes all). A new movie needs one
  (a test checks).
- Host presses **Start**: everyone with a movie gets a character from a movie someone else picked (never their own; least used movie first).
  Later joiners get one as soon as they pick a movie.
- Guests act like their character without saying it. They guess each other: 10 choices per person (the right one, up to 5 given to other
  guests, the rest given to nobody, from picked movies first). The same 10 every time; a guess can be changed until **End**.
- Score: right guess = 1 point to the guesser + 1 to the person guessed. Tie-break: sum of hours before the end each right guess was made
  (a changed guess counts from the change).
- `/reveal` (TV): lowest score first, one per tap, then the full table.

## Movie trivia

Separate scores, same players (a guest needs no movie to play). The host opens `/trivia` (from the host page) and
casts it to the TV. It runs by itself: 15 s to answer, 12 s showing the answer and % right, next question
(both change live with the − / + buttons on the TV screen: answer 5-120 s, reveal 3-60 s).
Guests tap "Play movie trivia" (or scan the TV's QR, which opens `/#trivia`); one answer per question, changeable until time is up
(the last one the server gets in time counts).
TV controls along the bottom: pause/resume (space), skip (voids an open question), void (a wrong answer: it stops
counting; "Count it" undoes), end (an open question is voided), continue. Awards at the end: most right, best percent
(20+ answers), most attempted. Questions: `data/trivia.json` (725: 5 per movie + 115 franchise: MCU, Lord of the
Rings, Disney, Pixar, DC, superheroes); about 65% from guest-picked movies, 20% other movies, 15% franchise, never
the same movie twice in a row. Reset trivia is on the host page (type TRIVIA); Wipe clears trivia too.

## Pages
- `/` guest page. A cookie remembers the guest; `/p/<token>` logs in on another phone (host page > Link shows a QR; the guest page shows it too).
- `/admin#KEY` host page, `/reveal#KEY` (the key is kept in the browser after the first visit). KEY = `PARTY_ADMIN_KEY` in `party.env`.
- Reveal (/reveal#KEY): music and sound made in the page (Web Audio, no files): first tap starts the music, whoosh + ding
  per player, drum roll before the winner, then crash, fanfare, applause and confetti. M mutes. `/reveal?demo` plays it
  with made-up players.
- `/links#KEY` recover links: every player's name and login link (Link shows a QR + Copy); movie and character stay
  hidden until tapped. The host page's "Recover links" button opens it.
- Saved games (host page): Save (named), Download, Load, Delete, Upload a downloaded file. A save is a full copy of the
  SQLite database in `/data/saves/<id>.db` + `<id>.json` (name, time, counts), in the `party_data` volume. Load saves the
  live game first ("Before load"); Reset, Wipe and Reset trivia also save first. The last 20 auto saves are kept, named ones
  never pruned. Loading swaps the live game for every guest: do it between parties.
- Host: Start, End, Reopen, Reset game (keeps players + movies; type RESET), Wipe everything (type WIPE), per player: Link, New character, Remove.
  Characters and scores are hidden until "Show characters + scores" (the host plays too).

## Deploy
```
scp -r app.py requirements.txt Dockerfile compose.yaml web data low-ones:~/party-app/
ssh low-ones 'cd ~/party-app && docker compose up -d --build'
```
`~/party-app/party.env` (600): `PARTY_ADMIN_KEY=...` and `PARTY_URL=https://party.low-ones.com`. Never print or commit it.
Caddy: `party.low-ones.com { reverse_proxy 127.0.0.1:8693 }`. Cloudflare A `party` -> 45.4.172.124, DNS only.

## Tests
`python -m pytest tests` in a venv with `requirements.txt` + httpx + pytest.
