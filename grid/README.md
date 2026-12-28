# Thin pool + NVMe health check (grid)

Pings healthchecks.io (check `grid-thin-pool`) every 15 minutes from **grid**
(Proxmox, `192.168.0.122`) with the `local-lvm` thin pool's use and the NVMe
media error count. Sends a `/fail` ping when:

- pool data use >= 90% (`DATA_MAX`)
- pool metadata use >= 80% (`META_MAX`)
- NVMe media errors > 27 (`MEDIA_BASELINE`, the count on 2026-12-28)

No ping at all (grid down, timer broken) also alerts after the grace time.

Why: on 2026-12-07 the overcommitted pool hit 100%. Proxmox paused every VM
on it (`io-error`), including Vault, so oracle's DDNS job failed for three
weeks before anyone noticed.

## Components

| File | Installed path | Purpose |
|------|----------------|---------|
| `thinpool-check.sh` | `/usr/local/bin/thinpool-check.sh` | Check + ping |
| `thinpool-check.service` | `/etc/systemd/system/` | oneshot runner |
| `thinpool-check.timer` | `/etc/systemd/system/` | every 15 min |
| *(env file)* | `/etc/thinpool-check.env` | **not in git**: `HC_URL=https://hc-ping.com/<uuid>` |

Healthchecks: period 15 min, grace 30 min. Needs `nvme-cli` for the media
error count (the script still checks the pool without it).

## Install

    sudo apt install -y nvme-cli
    sudo install -m 755 thinpool-check.sh /usr/local/bin/
    sudo install -m 644 thinpool-check.service thinpool-check.timer /etc/systemd/system/
    sudo -i
    umask 077
    read -rsp 'Ping URL: ' u; echo "HC_URL=$u" > /etc/thinpool-check.env; unset u; echo
    systemctl daemon-reload
    systemctl enable --now thinpool-check.timer

## Verify

    systemctl start thinpool-check.service
    journalctl -u thinpool-check -n 3 --no-pager

Dry run without pinging: `HC_URL=http://127.0.0.1:9 /usr/local/bin/thinpool-check.sh`
(add `DATA_MAX=50` to see a fail).
