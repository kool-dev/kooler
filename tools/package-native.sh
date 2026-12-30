#!/usr/bin/env bash
set -euo pipefail

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) platform=linux-amd64 ;;
  Linux-aarch64) platform=linux-arm64 ;;
  Darwin-arm64) platform=macos-arm64 ;;
  *) echo "Unsupported platform: $(uname -s) $(uname -m)" >&2; exit 1 ;;
esac
[[ $platform == "$1"-* ]]
version=$(awk -F'"' '/^    version: / {print $2}' package.blood)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
./kooler --version | grep -Fx "kooler $version"
suffix=""
if [[ ${GITHUB_REF_TYPE:-} == branch ]]; then
  suffix="-dev.${GITHUB_SHA:0:12}"
fi
name="kooler-$version$suffix-$platform"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/$name" dist
cp -R kooler console LICENSE README.md "$work/$name/"
if [[ $platform == macos-arm64 ]]; then
  otool -L kooler > "$work/$name/RUNTIME.txt"
  COPYFILE_DISABLE=1 tar -C "$work" -czf "dist/$name.tar.gz" "$name"
  checksum=(shasum -a 256)
else
  tar --sort=name --mtime="@${SOURCE_DATE_EPOCH:-0}" --owner=0 --group=0 --numeric-owner \
    -C "$work" -czf "dist/$name.tar.gz" "$name"
  checksum=(sha256sum)
fi
(
  cd dist
  "${checksum[@]}" "$name.tar.gz" > "$name.tar.gz.sha256"
  "${checksum[@]}" --check "$name.tar.gz.sha256"
)
mkdir "$work/extracted"
tar -xzf "dist/$name.tar.gz" -C "$work/extracted"
cd "$work/extracted/$name"
test -s console/index.html
if [[ $platform == macos-arm64 ]]; then
  codesign --verify --strict ./kooler
  test -s RUNTIME.txt
fi
./kooler --version | grep -Fx "kooler $version"
