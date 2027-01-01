#!/usr/bin/env bash
# Run from the repository root. The package selects the version; only
# archives reviewed for this checkout may be installed.
set -euo pipefail
version=$(awk -F'"' '/^    toolchain: / {print $2}' package.blood)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) target=linux-x86_64 ;;
  Linux-aarch64) target=linux-arm64 ;;
  Darwin-arm64) target=macos-arm64 ;;
  *) echo "Unsupported Blood runner" >&2; exit 1 ;;
esac
archive="blood-$version-$target.tar.gz"
checksum=$(awk -v name="$archive" '$2 == name {print $1}' tools/blood.sha256)
[[ $checksum =~ ^[0-9a-f]{64}$ ]] || { echo "Missing checksum for $archive" >&2; exit 1; }
cd "${RUNNER_TEMP:?}"
curl -fsSL --retry 3 "https://github.com/anomalyco/blood/releases/download/v$version/$archive" -o "$archive"
if [[ $target == macos-* ]]; then
  echo "$checksum  $archive" | shasum -a 256 -c -
else
  echo "$checksum  $archive" | sha256sum -c -
fi
mkdir blood
tar -xzf "$archive" -C blood
echo "$RUNNER_TEMP/blood" >> "${GITHUB_PATH:?}"
