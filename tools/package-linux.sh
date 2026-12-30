#!/usr/bin/env bash
set -euo pipefail

[[ $(uname -s) == Linux ]]
case $(uname -m) in
  x86_64) arch=amd64 ;;
  aarch64) arch=arm64 ;;
  *) echo "Unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac
version=$(awk -F'"' '/^    version: / {print $2}' package.blood)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
./kooler --version | grep -Fx "kooler $version"

name="kooler-$version-linux-$arch"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/$name" dist
cp -R kooler console LICENSE README.md "$work/$name/"
tar --sort=name --mtime="@${SOURCE_DATE_EPOCH:-0}" --owner=0 --group=0 --numeric-owner \
  -C "$work" -czf "dist/$name.tar.gz" "$name"
(
  cd dist
  sha256sum "$name.tar.gz" > "$name.tar.gz.sha256"
  sha256sum --check "$name.tar.gz.sha256"
)
mkdir "$work/extracted"
tar -xzf "dist/$name.tar.gz" -C "$work/extracted"
cd "$work/extracted/$name"
test -s console/index.html
./kooler --version | grep -Fx "kooler $version"
