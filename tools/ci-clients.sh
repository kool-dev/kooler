#!/usr/bin/env bash
set -euo pipefail
bin=$(mktemp -d)
trap 'rm -rf "$bin"' EXIT
export PATH="$bin:$PATH"
fetch() {
  curl --retry 3 -fsSL "$1" -o "$bin/$2"
  echo "$3  $bin/$2" | sha256sum -c -
}
fetch https://github.com/restic/restic/releases/download/v0.20.0/restic_0.20.0_linux_amd64.bz2 restic.bz2 \
  0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7
bunzip2 "$bin/restic.bz2"
chmod +x "$bin/restic"
fetch https://github.com/rclone/rclone/releases/download/v1.76.1/rclone-v1.76.1-linux-amd64.zip rclone.zip \
  76e009a1d5d9325eeec3f9e0f6140c48f7b06a8cc66cec4d8ce8f1024ffa6c31
unzip -jq "$bin/rclone.zip" '*/rclone' -d "$bin"
fetch https://releases.hashicorp.com/terraform/1.14.3/terraform_1.14.3_linux_amd64.zip terraform.zip \
  178b2a602251bb68b94732aceca2cc1023d87597cb83dba92cab31b6689edb4d
unzip -q "$bin/terraform.zip" terraform -d "$bin"
aws --version
composer install --working-dir=tests/php --no-plugins --no-scripts --no-interaction --prefer-dist
uv run --python 3.12 --with boto3==1.45.9 --with duckdb==1.4.4 \
  --with duckdb-extension-httpfs==1.4.4 python tests/clients.py php aws terraform rclone duckdb restic
