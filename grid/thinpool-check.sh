#!/usr/bin/env bash
# thinpool-check.sh: ping Healthchecks with grid's thin pool and NVMe health.
# Fails (/fail) when the pool's data or metadata use crosses its limit,
# or the NVMe media error count goes above the baseline.
set -uo pipefail

: "${HC_URL:?HC_URL not set}"
POOL="${POOL:-pve/data}"
DATA_MAX="${DATA_MAX:-90}"
META_MAX="${META_MAX:-80}"
NVME_DEV="${NVME_DEV:-/dev/nvme0}"
MEDIA_BASELINE="${MEDIA_BASELINE:-27}"

read -r data meta < <(lvs --noheadings -o data_percent,metadata_percent "$POOL")
media=$(nvme smart-log "$NVME_DEV" 2>/dev/null | awk -F: '/media_errors/{gsub(/[ ,]/,"",$2); print $2}')

problems=()
[ -n "$data" ] || problems+=("could not read pool $POOL")
[ -n "$data" ] && awk -v v="$data" -v m="$DATA_MAX" 'BEGIN{exit !(v>=m)}' && problems+=("pool data ${data}% >= ${DATA_MAX}%")
[ -n "$meta" ] && awk -v v="$meta" -v m="$META_MAX" 'BEGIN{exit !(v>=m)}' && problems+=("pool metadata ${meta}% >= ${META_MAX}%")
[ -n "$media" ] && [ "$media" -gt "$MEDIA_BASELINE" ] && problems+=("NVMe media errors ${media} > ${MEDIA_BASELINE}")

msg="pool ${POOL} data=${data:-?}% meta=${meta:-?}% nvme_media_errors=${media:-?}"
if [ ${#problems[@]} -gt 0 ]; then
  msg="FAIL: $(IFS='; '; echo "${problems[*]}") | $msg"
  url="${HC_URL}/fail"
else
  url="$HC_URL"
fi
echo "$msg"
curl -fsS -m 10 --retry 3 --retry-delay 2 --data-raw "$msg" "$url" >/dev/null || echo "warning: healthcheck ping failed"
exit 0
