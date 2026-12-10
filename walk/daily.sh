#!/bin/bash
# The morning walk: every image in IMAGES, one after the other, each report
# kept under reports/<date>/<tag>/ with a summary.md on top.
#
#   IMAGES   space-separated (default: the :develop and :main images)
#   KEEP_DAYS  how long reports are kept (default 30)
#   WALK_REPO  where failures are filed (default pegasus-isi/studio-webapp);
#              needs a token, see file_issue.py
#
# From cron, on a host with docker and python3:
#   17 11 * * *  $HOME/studio-walk/walk/daily.sh >> $HOME/studio-walk/daily.log 2>&1
#
# :develop is what the next release would ship, :main is what users have now.
# Walking both says whether a finding is new or already live.
set -uo pipefail
cd "$(dirname "$0")"

IMAGES="${IMAGES:-ghcr.io/pegasus-isi/studio-webapp:develop ghcr.io/pegasus-isi/studio-webapp:main}"
DAY=$(date -u +%Y-%m-%d)
OUT="$PWD/../reports/$DAY"
mkdir -p "$OUT"
status=0

for image in $IMAGES; do
    tag="${image##*:}"
    echo "=== $(date -u +%FT%TZ) walking $image"
    IMAGE="$image" ./run.sh
    echo "$image" > report/image.txt
    python3 summarize.py report > /dev/null || status=1
    rm -rf "$OUT/$tag"
    cp -r report "$OUT/$tag"
    # One open issue per failing image; closed by the first walk that passes.
    # Does nothing without a token (see file_issue.py).
    python3 file_issue.py "$OUT/$tag" --tag "$tag" --repo "${WALK_REPO:-pegasus-isi/studio-webapp}"
    # The home is rebuilt by the next walk; nothing in it is worth keeping.
    rm -rf .home
done

{
    echo "# Studio walk, $DAY"
    for image in $IMAGES; do
        tag="${image##*:}"
        echo
        sed 's/^#/##/' "$OUT/$tag/summary.md"
    done
} > "$OUT/summary.md"
ln -sfn "$DAY" "$PWD/../reports/latest"
find "$PWD/../reports" -mindepth 1 -maxdepth 1 -type d -mtime "+${KEEP_DAYS:-30}" -exec rm -rf {} +
echo "=== $(date -u +%FT%TZ) done, status $status: $OUT/summary.md"
exit $status
