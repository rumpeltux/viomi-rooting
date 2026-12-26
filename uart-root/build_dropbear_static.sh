#!/usr/bin/env bash
# Build a static armv7 musl Dropbear multi-binary (v2024.86) with native ssh-ed25519
# and scp support that runs directly on TinaLinux 3.4.39 (no external .so dependencies).
set -euo pipefail

DROPBEAR_VER="2024.86"
OUT_PATH="${1:-./dropbearmulti-armv7}"
OUT_DIR="$(cd "$(dirname "$OUT_PATH")" && pwd)"
OUT_FILE="$(basename "$OUT_PATH")"

docker run --rm --platform linux/arm/v7 -v "$OUT_DIR:/out" alpine:3.20 sh -eu -c "
apk add --no-cache build-base zlib-dev zlib-static curl
cd /tmp
curl -sSL https://matt.ucc.asn.au/dropbear/releases/dropbear-${DROPBEAR_VER}.tar.bz2 | tar xj
cd dropbear-${DROPBEAR_VER}
./configure \
  --disable-lastlog --disable-utmp --disable-utmpx --disable-wtmp --disable-wtmpx \
  --enable-static LDFLAGS='-static' \
  CFLAGS='-Os -march=armv7-a -mfpu=neon-vfpv4 -mfloat-abi=hard'
make -j\$(nproc) PROGRAMS='dropbear dbclient dropbearkey scp' MULTI=1 STATIC=1 strip
cp dropbearmulti '/out/${OUT_FILE}'
"

ls -lh "$OUT_PATH"
file "$OUT_PATH" || true
