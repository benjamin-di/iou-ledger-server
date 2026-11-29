#!/usr/bin/env bash
set -euo pipefail
image="${1:?image digest required}"
revision="${2:?source revision required}"
version="${3:?package version required}"
[[ "$image" =~ @sha256:[a-f0-9]{64}$ ]] || { echo 'An exact image digest is required' >&2; exit 2; }
docker pull --quiet "$image" >/dev/null
[ "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" = "$revision" ]
[ "$(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image")" = "$version" ]
docker run --rm --network none --read-only --user 1000:1000 --tmpfs /data:uid=1000 --tmpfs /tmp:uid=1000 \
    --entrypoint python "$image" \
    -c 'import iou_ledger, sys; assert iou_ledger.__version__ == sys.argv[1]' "$version"
rc=0
timeout 60 docker run --rm --network none --read-only --user 1000:1000 --tmpfs /data:uid=1000 --tmpfs /tmp:uid=1000 \
    "$image" serve-mcp || rc=$?
[ "$rc" != 0 ] || { echo "Expected missing-bearer refusal on serve-mcp, got exit 0" >&2; exit 1; }
