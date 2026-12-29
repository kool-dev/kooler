#!/bin/sh
set -eu
cd "$(dirname "$0")"
here=$PWD
studio=${BLOODSHOT_DIR:-"$HOME/Code/anomalyco/bloodshot-kooler"}
cd "$studio"
pin=95dba6529a6bc4bb63fb4235ddf598bb62b647b9
[ "$(git rev-parse HEAD)" = "$pin" ] || { echo "Expected Bloodshot $pin" >&2; exit 1; }
if [ "$(uname -s)" = Darwin ]; then
    export BLOODSHOT_DENOISE=${BLOODSHOT_DENOISE-oidn}
    export BLOODSHOT_DENOISE_QUALITY=${BLOODSHOT_DENOISE_QUALITY-balanced}
fi
mkdir -p target
short=false
name=kooler
shutter=15..40:2,63..136:2,176..204:2,624..1056:2
sections='macro:0:2.75,brand:2.75:10,hardware:10:26,console:26:30,cli:32:36,deploy:36:40,resolve:40:44'
if [ "${1:-}" = x ]; then
    shift
    short=true
    name=kooler-demo
    shutter=15..40:2,48..243:2,317..354:2,514..545:2,568..768:2
    sections='macro:0:2,brand:2:5,client:5:8,console:8:10,hardware:10:24,deploy:24:28,resolve:28:32'
fi
sed "s/^priv const SOCIAL: bool = false/priv const SOCIAL: bool = $short/" "$here/kooler.blood.in" > src/examples/flagship/kooler.blood
cp "$here/kool.png" "$here/buckets.png" "$here/objects.png" "$here/docker.png" "$here/kubernetes.png" "$here/helm.png" target/
./scripts/bloodshot build kooler
expose() {
    ./target/kooler --shutter-samples 1 --shutter-range "$shutter" "$@"
}
case "${1:-hd}" in
    hd|uhd)
        if [ "${1:-hd}" = uhd ]; then
            expose --size 3840x2160 --render "$here/$name-4k.mp4"
        else
            expose --render "$here/$name.mp4"
        fi
        cp target/kooler.wav "$here/$name.wav"
        ;;
    qa)
        ./target/kooler --lint
        bloodshot qa --audio target/kooler.wav --sections "$sections"
        ;;
    *) exec ./target/kooler "$@" ;;
esac
