#!/usr/bin/env bash
# GitHub's Linux amd64 runners. Only the live cluster tests need kind.
set -euo pipefail
cd "$(mktemp -d)"
curl -fsSL --retry 3 https://github.com/yannh/kubeconform/releases/download/v0.7.0/kubeconform-linux-amd64.tar.gz -o kubeconform.tgz
echo 'c31518ddd122663b3f3aa874cfe8178cb0988de944f29c74a0b9260920d115d3  kubeconform.tgz' | sha256sum -c -
tar -xzf kubeconform.tgz kubeconform
if [[ ${1:-} == kind ]]; then
  curl -fsSL --retry 3 https://github.com/kubernetes-sigs/kind/releases/download/v0.30.0/kind-linux-amd64 -o kind
  echo '517ab7fc89ddeed5fa65abf71530d90648d9638ef0c4cde22c2c11f8097b8889  kind' | sha256sum -c -
  chmod +x kind
  curl -fsSL --retry 3 https://github.com/vmware-tanzu/velero/releases/download/v1.19.0/velero-v1.19.0-linux-amd64.tar.gz -o velero.tgz
  echo '048d6965f152e9fe3e39e290caa3e8297009eaaa071946ff414417de20281ffe  velero.tgz' | sha256sum -c -
  tar -xzf velero.tgz --strip-components=1 velero-v1.19.0-linux-amd64/velero
fi
pwd >> "$GITHUB_PATH"
