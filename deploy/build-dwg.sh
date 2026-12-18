#!/usr/bin/env bash
# Run without root privileges in an empty build directory, both in CI and on Ubuntu.
set -euo pipefail
cd -- "$1"
archive=libredwg-0.14.tar.xz
curl --fail --silent --show-error --location --retry 3 --max-time 120 \
    "https://github.com/LibreDWG/libredwg/releases/download/0.14/$archive" --output "$archive"
echo "62ebb73b984f865960f20ed26619ea5f8789d5e3fd088fa40a2598384da81275  $archive" | sha256sum -c -
tar -xf "$archive"
(
    cd libredwg-0.14
    ./configure --enable-release --disable-bindings --disable-docs --disable-shared --disable-write
    make -j2 -C src
    make -j2 -C programs dwg2dxf
)
install -m 0755 libredwg-0.14/programs/dwg2dxf dwg2dxf
install -m 0644 libredwg-0.14/test/test-data/example_2000.dwg example.dwg
