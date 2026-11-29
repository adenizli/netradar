#!/usr/bin/env bash
# Build the pinned differential-benchmark reference decoder (issue #14).
#
# dump1090-mutability v1.14 is the only maintained-lineage dump1090 that still
# demodulates 2.0 MS/s CU8 natively (demod_2000.c), so it can read NetRadar's
# recordings byte for byte. dump1090-fa 11.1 and readsb 3.16.21 hard-code
# 2.4 MS/s; see docs/DIFFERENTIAL_BENCHMARK.md.
#
# The tarball is verified by SHA-256 before anything is compiled. The result
# lives outside tracked sources (default .netradar-run/reference, ignored by
# Git) and is never used by the production receiver. Building needs a C
# compiler, make and librtlsdr headers only because dump1090.c includes them;
# the benchmark runs the binary with --ifile and never opens an SDR.
#
# Usage: tools/build_reference_decoder.sh [DEST_DIR]
set -euo pipefail

TAG="v1.14"
URL="https://github.com/mutability/dump1090/archive/refs/tags/${TAG}.tar.gz"
SHA256="050870dbbe85eca083ea4a9692b8a6ef7ce8bf3e5e49d6d42dfc1e33e34fb73a"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${1:-$ROOT/.netradar-run/reference}/dump1090-mutability-${TAG}"

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
    else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
curl -fsSL --retry 2 -o "$work/source.tar.gz" "$URL"
actual="$(sha256_of "$work/source.tar.gz")"
if [[ "$actual" != "$SHA256" ]]; then
    echo "build_reference_decoder: SHA-256 mismatch for $URL: $actual" >&2
    exit 1
fi
tar -xzf "$work/source.tar.gz" -C "$work"
src="$work/dump1090-${TAG#v}"

rtl_cflags="" rtl_libs="-lrtlsdr" extra_libs="-lpthread -lm"
if command -v pkg-config >/dev/null 2>&1 && pkg-config --exists librtlsdr; then
    rtl_cflags="$(pkg-config --cflags librtlsdr)"
    rtl_libs="$(pkg-config --libs librtlsdr)"
elif command -v brew >/dev/null 2>&1 && prefix="$(brew --prefix librtlsdr 2>/dev/null)"; then
    rtl_cflags="-I$prefix/include"
    rtl_libs="-L$prefix/lib -lrtlsdr"
fi
[[ "$(uname -s)" == "Linux" ]] && extra_libs="$extra_libs -lrt"
cc_bin="${CC:-cc}"
# -fcommon: the 2016 sources define globals in a header, which GCC >= 10 rejects by default.
cflags="-O2 -g -Wall -W -fcommon $rtl_cflags"
make -C "$src" dump1090 CC="$cc_bin" CFLAGS="$cflags" LIBS="$extra_libs" \
    LIBS_RTL="$rtl_libs" DUMP1090_VERSION="$TAG" >"$work/build.log" 2>&1 || {
    tail -n 40 "$work/build.log" >&2
    exit 1
}

mkdir -p "$DEST"
install -m 0755 "$src/dump1090" "$DEST/dump1090"
compiler="$("$cc_bin" --version 2>/dev/null | head -n 1)"
python3 - "$DEST/build.json" <<EOF
import json, sys
json.dump({
    "schema": "netradar.reference-build/1",
    "implementation": "dump1090-mutability",
    "tag": "$TAG",
    "source_url": "$URL",
    "source_sha256": "$SHA256",
    "binary_sha256": "$(sha256_of "$DEST/dump1090")",
    "compiler": """$compiler""",
    "cflags": "$cflags",
    "platform": "$(uname -srm)",
}, open(sys.argv[1], "w"), indent=2)
EOF
echo "$DEST/dump1090"
