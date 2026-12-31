# Drive logs API

Every drive a car Pi logs (BatHub, OBD Diagnostics experience) is uploaded here and kept for analysis. Runs on the
low-ones VPS as the `drive_api` container behind Caddy at https://drive.low-ones.com. Files and the SQLite index live
in the `drive_data` volume: `vehicles/<VIN>/<year>/<month>/<drive id>.jsonl.gz` plus a `.summary.json` per drive.
How uploads, ids and tokens work: the docstring in `app.py`. The summary: `summary.py`.

## Tokens (on low-ones)

One per Pi (the Pi can move between cars; the VIN comes from the log) and one per reader:

```
docker exec drive_api python app.py token add bathub-6ff4
docker exec drive_api python app.py token list
docker exec drive_api python app.py vehicle 1G1RH6E47EU162649 Volt
```

`token add` prints the token once. Send it straight to the Pi; never paste it into chat.

## Marks

BatBelt's Car tab (or Siri: "Mark it in BatBelt") posts a mark when something happens in the car; each drive's
summary lists the marks inside it. The phone has its own token (`token add batbelt-phone`), pasted into BatBelt
Settings > Car.

## Deploy (on low-ones)

```
cd ~/drive-api
docker compose up -d --build
```

Caddy (`/etc/caddy/Caddyfile`, needs sudo), then `sudo systemctl reload caddy`:

```
drive.low-ones.com {
    reverse_proxy 127.0.0.1:8694
}
```

## Tests

`python3 tests/test_api.py` (needs fastapi + httpx; uses a temp folder).
