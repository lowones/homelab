# Family photos API

Backs the family travel displays (design doc: Family Travel Displays). Runs on the low-ones VPS as the
`photos_api` container behind Caddy at https://photos.low-ones.com. Photos live in Cloudflare R2; the API only
keeps records (SQLite in the `photos_data` volume) and hands out one-time upload links.

## Deploy (on low-ones)

```
cd ~/photos-api
docker compose up -d --build
```

`r2.env` (not in git, mode 600) holds:

```
R2_ENDPOINT=https://<account id>.r2.cloudflarestorage.com
R2_BUCKET=family-photos
R2_ACCESS_KEY_ID=...
R2_SECRET_ACCESS_KEY=...
```

Caddy (`/etc/caddy/Caddyfile`, needs sudo):

```
photos.low-ones.com {
    reverse_proxy 127.0.0.1:8690
}
```

## Tokens

```
docker exec photos_api python app.py token add NAME
docker exec photos_api python app.py token list
docker exec photos_api python app.py token revoke NAME
```

`add` prints the token once; only its hash is stored. Never paste it into a chat.

## Tests

`python3 tests/test_api.py` (needs fastapi + httpx; R2 is stubbed).
