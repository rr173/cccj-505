#!/usr/bin/env bash
#
# RSS scenario from the specification.
#
#   4096 x 8192 non-interlaced RGBA8, a SINGLE IDAT larger than the
#   64 MiB memory budget, uploaded in <=64 KiB fragments.  The producer
#   (gen_big) runs as a separate process and is excluded from the
#   consumer's RSS measurement.  The consumer peak is measured two ways:
#     1. its own /proc/self VmHWM high-water mark;
#     2. an external Python sampler reading /proc/<pid>/status VmRSS.
#
# The headline case uses an incompressible (PRNG) image so the one IDAT
# really exceeds 64 MiB; raw-filtered and predictor cases are also run.
set -euo pipefail

cd "$(dirname "$0")"
make --no-print-directory all

LIMIT_KIB=$((64 * 1024))
W=4096
H=8192
TMPD="$(mktemp -d)"
trap 'rm -rf "$TMPD" /tmp/consumer.out' EXIT

# name gen_mode consumer_random width height frag
run_case() {
    local name=$1 gmode=$2 crand=$3 w=$4 h=$5 frag=$6
    local png="$TMPD/$name.png"
    echo "== case: $name (${w}x${h}, gen_mode=$gmode, frag=$frag) =="

    ./build/gen_big "$w" "$h" "$gmode" >"$png"
    local size
    size=$(stat -c %s "$png")
    echo "png size: ${size} bytes ($((size / 1024 / 1024)) MiB)"

    # 1. Self-reported high-water mark, fed through a pipe so the
    #    producer remains a separate, independently-metered process.
    ./build/consume_big "$w" "$h" "$frag" "$crand" <"$png"

    # 2. Independent external sampler of the same run.
    INPUT_FILE="$png" python3 -I tools/rss_poll.py \
        ./build/consume_big "$w" "$h" "$frag" "$crand"
    grep -q ' OK$' /tmp/consumer.out

    # 3. The CRC-pause guarantee on the same single-IDAT file.
    ./build/pause_test "$w" "$h" "$crand" <"$png"
    echo "PASS"
    echo
}

# Headline: incompressible single IDAT (>64 MiB), 64 KiB uploads.
run_case big_random  2 1 "$W" "$H" 65536
# Same geometry, compressible data, both filter styles.
run_case big_none    0 0 "$W" "$H" 65536
run_case big_filter  1 0 "$W" "$H" 65536
# Smaller images with aggressive/odd fragment sizes.
run_case mid_byte    2 1 1024 2048 1
run_case mid_odd     1 0 1024 2048 37

echo
echo "Budget limit: ${LIMIT_KIB} KiB. All runs must stay below it."
echo "ALL RSS SCENARIOS PASSED"
