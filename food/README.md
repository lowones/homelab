# Food diary API

Backup and sync for BatBelt's Fit > Calories (and later a web app). Runs on the low-ones VPS as the `food_api`
container behind Caddy at https://food.low-ones.com. SQLite in the `food_data` volume; a copy goes to
`/data/backups` once a day (30 kept). See the docstring in `app.py` for how sync works.

## Web page

https://food.low-ones.com/ shows and edits the diary: Diary (a day, its meals, calories and macros against the
goals, week strip, streak), Progress (weight chart, changes, logging) and Reports (week / month / year), plus a CSV
download of every entry. Editing: goals, weigh-ins, entries (amount, serving, meal, date, delete), quick add, Add food
(search), Copy from yesterday. It signs in with a food token (kept in that browser), loads `/v1/export` once, then
saves and pulls with `/v1/sync` like the phone. Files:
`web/index.html`, `web/app.js`, `web/calc.js`. `calc.js` repeats BatBelt's goal, macro, net-carb and streak math
(CalorieStore.swift); change both together.

## Food search

`GET /v1/foods/search?q=` returns saved foods (favorites first), the built-in USDA basics (`data/usda_foods.json`, a
copy of BatBelt's, same ranking as the app) and USDA branded foods. Branded needs a free key in `~/food-api/food.env`
on low-ones (mode 600, not in git), then `docker compose up -d`:

```
USDA_KEY=...
```

## Deploy (on low-ones)

```
cd ~/food-api
docker compose up -d --build
```

Caddy (`/etc/caddy/Caddyfile`, needs sudo), then `sudo systemctl reload caddy`:

```
food.low-ones.com {
    reverse_proxy 127.0.0.1:8691
}
```

DNS: Cloudflare A record `food` -> the VPS, DNS only (not proxied).

## Tokens

```
docker exec food_api python app.py token add NAME
docker exec food_api python app.py token list
docker exec food_api python app.py token revoke NAME
```

`add` prints the token once; only its hash is stored. A second `add` with the same NAME gives the same person
another token (the web app, a second phone). Never paste a token into a chat.

## Backups

`docker exec food_api python app.py backup` writes today's copy now. Copy one out:
`docker cp food_api:/data/backups/food-YYYY-MM-DD.db .`

## Tests

`python3 tests/test_api.py` (needs fastapi + httpx).
`jsc tests/test_calc.js` from `food/` (macOS: `/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc`).
