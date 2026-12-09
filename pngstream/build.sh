#!/usr/bin/env bash
# Direct build (no make), useful when the sandbox restricts sub-shells.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p build
WFLAGS="-O2 -g -Wall -Wextra -Wpedantic -std=c11 -D_POSIX_C_SOURCE=200809L"
INCLUDES="-Iinclude -Itools"

gcc $WFLAGS $INCLUDES -c src/pngstream.c -o build/pngstream.o
gcc $WFLAGS $INCLUDES tests/test_pngstream.c build/pngstream.o -o build/test_pngstream -lz
gcc $WFLAGS $INCLUDES tools/gen_big.c -o build/gen_big -lz
gcc $WFLAGS $INCLUDES tools/consume_big.c build/pngstream.o -o build/consume_big -lz
gcc $WFLAGS $INCLUDES tools/pause_test.c build/pngstream.o -o build/pause_test -lz
gcc $WFLAGS tools/verify_libpng.c -o build/verify_libpng -lpng
echo "build OK"
