# iperf3 server for the RV network test

The far end of `rv-tv/nettest.py`'s call-like UDP stream and its speed check. Runs on the low-ones VPS
(A2 Hosting, Detroit) as the `iperf3` container, port 5201 TCP + UDP, open to the internet but with
iperf3's own sign-in: a client needs the username, the password and the public key. `--server-bitrate-limit`
caps one test at 400 Mbit/s so a stranger cannot use the VPS as a speed-test host for long.

## Files (on low-ones, `~/iperf3`, not in git)

- `keys/private.pem` (mode 640; the container runs as uid 10002 in group 1972 `matrix`, the owner's group, to read it), `keys/users.csv` (`user,sha256(`{user}password`)`)
- `keys/public.pem` is also copied to neverland: `~/.config/rv-tv/iperf3-public.pem`

neverland `rv-tv/tv.env` (never print it):

```
TV_NETTEST_IPERF=lowones=service.low-ones.com
TV_NETTEST_IPERF_USER=rvtv
TV_NETTEST_IPERF_PASSWORD=...
TV_NETTEST_IPERF_PUBKEY=/Users/lowone/.config/rv-tv/iperf3-public.pem
```

## Deploy (on low-ones)

```
cd ~/iperf3
docker compose up -d --build
```

New password: write a new line in `keys/users.csv` (`echo -n "{rvtv}NEWPASS" | sha256sum`), change
`TV_NETTEST_IPERF_PASSWORD` in tv.env, then `docker compose restart`.
