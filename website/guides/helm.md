# Kubernetes with Helm

Add the repository once. The [Helm index](/kooler/index.yaml) lists all published versions.

```sh
helm repo add kooler https://kool-dev.github.io/kooler/
helm repo update kooler
helm search repo kooler/kooler --versions
```

Use the [chart in this repository](deploy/kooler/README.md) with Linux
amd64 or arm64 nodes. Choose a profile before creating the storage claims:

| Mode | Storage | What happens if a pod fails |
| --- | --- | --- |
| [Standalone](https://github.com/kool-dev/kooler/blob/main/deploy/kooler/values-small.yaml) (`kooler serve`, `mode: single`) | One PVC, 10 GiB in the small profile | Kubernetes restarts the server on the same storage. |
| [Cluster](https://github.com/kool-dev/kooler/blob/main/deploy/kooler/values-ha.yaml) (`kooler cluster`, `mode: ha`) | Three independent 100 GiB PVCs | Two surviving nodes can elect a leader and continue serving requests. |

These counts assume the default single-volume layout. For a separate
HDD on each node, see [cold volumes](deploy/kooler/README.md#optional-cold-volume-per-pod-v0150-and-later).

Cluster mode uses Raft automatically. Each node stores a full copy. Point
clients at the same S3 Service regardless of which node leads. For one
server on replicated storage, see the [standalone CSI option](deploy/kooler/README.md#install).

For a new single-pod installation, use a cluster with a default StorageClass.
Use the [public Helm repository](https://kool-dev.github.io/kooler/) with `KOOLER_ACCESS_KEY` and `KOOLER_SECRET_KEY` set in your shell. For a
shared cluster, provision `kooler-credentials` with your secret manager.

```sh
kubectl create namespace storage
printf 'KOOLER_ACCESS_KEY=%s\nKOOLER_SECRET_KEY=%s\n' \
  "${KOOLER_ACCESS_KEY:?}" "${KOOLER_SECRET_KEY:?}" |
  kubectl -n storage create secret generic kooler-credentials --from-env-file=/dev/stdin
helm upgrade --install storage kooler/kooler -n storage \
  --version 0.18.1 --set storage=10Gi,workers=2 \
  --wait --timeout 10m
kubectl -n storage port-forward svc/storage 9000:9000
```

Pods can reach `http://storage.storage.svc:9000`. While port forwarding
runs, you can use the [AWS CLI examples](/kooler/clients/).

For [three-voter HA](deploy/kooler/README.md#three-voter-ha),
start with fresh volumes and a dedicated peer TLS Secret. Follow the two-step
bootstrap procedure before sending traffic. Never switch an existing release
between single and HA mode. See [online backups](deploy/kooler/README.md#online-ha-backups)
and [voter replacement](deploy/kooler/README.md#replace-one-lost-ha-volume).
Migrating from the 0.5.0 HA format requires fresh claims.
