#!/bin/sh
set -eu
output=${1:?Supply a new evidence directory}
archive=/tmp/bitcoin-31.0-x86_64-linux-gnu.tar.gz
curl --fail --location --retry 3 \
  https://bitcoincore.org/bin/bitcoin-core-31.0/bitcoin-31.0-x86_64-linux-gnu.tar.gz \
  --output "$archive"
printf "%s  %s\n" d3e4c58a35b1d0a97a457462c94f55501ad167c660c245cb1ffa565641c65074 "$archive" | sha256sum --check --strict
mkdir -p /opt/bitcoin
tar -xzf "$archive" --strip-components=1 -C /opt/bitcoin
rm "$archive"
cd /app
BLOOD_EXE=/opt/blood/blood python3 scripts/blood-regtest.py \
  --gateway /artifacts/noncetake --bitcoind /opt/bitcoin/bin/bitcoind --output "$output"
