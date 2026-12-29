#!/usr/bin/env bash
# Package the chart from the release commit without changing local kind builds.
set -euo pipefail
ref=${1:?commit or tag}
out=${2:?output directory}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git archive "$ref" deploy/kooler package.blood | tar -x -C "$work"
chart=$work/deploy/kooler
version=$(sed -n 's/^version: //p' "$chart/Chart.yaml")
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
if [[ $ref == v* ]]; then
  [[ $ref == "v$version" ]]
fi
grep -Fxq "appVersion: \"$version\"" "$chart/Chart.yaml"
grep -Fxq "    version: \"$version\"" "$work/package.blood"
image="ghcr.io/kool-dev/kooler:$version"
sed -i "s|^image: kooler:local$|image: $image|" "$chart/values.yaml"
grep -Fxq "image: $image" "$chart/values.yaml"
helm lint --strict "$chart"
mkdir -p "$out"
helm package "$chart" --destination "$out"
archive="$out/kooler-$version.tgz"
for profile in small ha; do
  helm template storage "$archive" -f "$chart/values-$profile.yaml" > "$work/$profile.yaml"
  grep -Fq "image: \"$image\"" "$work/$profile.yaml"
done
grep -Eq '^  replicas: 1$' "$work/small.yaml"
grep -Eq '^  replicas: 3$' "$work/ha.yaml"
