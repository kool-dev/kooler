#!/bin/sh
set -eu
cd "$(dirname "$0")"
here=$PWD
studio=${BLOODSHOT_DIR:?Set BLOODSHOT_DIR to the Bloodshot checkout}
cd "$studio"
mkdir -p target
cp "$here/kooler.blood.in" src/examples/flagship/kooler.blood
cp "$here/"*.png target/
./scripts/bloodshot build kooler
if [ "$#" -eq 0 ]; then
    set -- --render "$here/kooler.mp4"
fi
exec ./target/kooler "$@"
