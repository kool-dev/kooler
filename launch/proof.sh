#!/bin/sh
# Review the encoded movie without tracing the scene again.
set -eu
cd "$(dirname "$0")"
case "${1:-hd}" in
    hd)
        movie=$PWD/kooler.mp4
        sheet=$PWD/preview.png
        frames="7 29 54 83 110 143 171 201 290 370 423 466 490 566 661 698 757 775 841 943 996"
        ;;
    x)
        movie=$PWD/kooler-demo.mp4
        sheet=$PWD/preview-x.png
        frames="7 29 46 70 96 158 185 223 292 372 494 558 611 653 727"
        ;;
    *) echo "usage: sh launch/proof.sh [hd|x]" >&2; exit 2 ;;
esac
bloodshot project probe "$movie"
review=$(mktemp -d "$PWD/.review.XXXXXXXX")
echo "Review frames in $review"
bloodshot project init "$movie" --rate 24 -o "$review/master.json"
mkdir "$review/sheet"
for frame in $frames; do
    bloodshot project still "$review/master.json" --at "f$frame" -o "$review/sheet/$(printf '%03d' "$frame").png"
done
bloodshot sheet --in "$review/sheet" --cols 3 --tile-w 480 --gap 0 --out "$sheet"
check_sequence() {
    section=$1
    frame=$2
    mkdir "$review/$section"
    while [ "$frame" -le "$3" ]; do
        bloodshot project still "$review/master.json" --at "f$frame" -o "$review/$section/$(printf '%03d' "$frame").png"
        frame=$((frame+1))
    done
    bloodshot sheet --in "$review/$section" --cols 4 --tile-w 288 --out "$review/$section.png"
    bloodshot qa --frames "$review/$section" --fps 24
}
check_sequence impact 17 30
check_sequence cluster 426 437
if [ "${1:-hd}" = x ]; then
    check_sequence compass 34 54
    check_sequence title 72 98
    check_sequence upload 180 203
    check_sequence browser 204 243
    check_sequence fan 317 354
    check_sequence rings 514 545
    check_sequence deploy 566 583
    check_sequence close 661 684
    check_sequence opening 111 128
    check_sequence logos 596 611
else
    check_sequence compass 46 65
    check_sequence drips 80 95
    check_sequence split 779 794
    check_sequence logos 884 899
fi
