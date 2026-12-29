# Kooler on Kubernetes

Each release creates an internal S3 Service, one StatefulSet pod and a persistent
volume claim. Keep the StatefulSet at one replica. Increasing the replica count
creates independent stores behind the same Service, so clients can read different
objects on consecutive requests. The chart rejects `--set replicas=...`.

| Profile | Workers | Volume | Recovery |
| --- | ---: | --- | --- |
| `values-small.yaml` | 2 | 10 GiB, ReadWriteOnce | Restart on the same storage. A local disk ties recovery to its node. |
| defaults | 4 | 100 GiB, ReadWriteOnce | Depends on the default StorageClass. |
| `values-replicated.yaml` | 8 | 100 GiB, ReadWriteOncePod | Reattach the replicated volume to a replacement pod after the old writer is fenced. |

For a multi-node cluster, use the replicated profile with an existing CSI block
StorageClass that replicates across the failure domains you need. The driver
must support ReadWriteOncePod, durable flushes, exclusive attachment and safe
detach on node loss. Use a Linux filesystem such as ext4 or XFS. Kubernetes
1.29+ is required for this profile. The chart cannot verify a driver's replication
policy or fencing guarantees. Do not use an ordinary shared network filesystem
for the SQLite WAL.

## Install

Build with `make image` from the repository root and publish `kooler:local`
to a private registry accessible to the cluster. Set `IMAGE` to its immutable
image reference. Create the namespace and provision a Secret named
`kooler-credentials` with `KOOLER_ACCESS_KEY` and `KOOLER_SECRET_KEY` using
your secret manager. Keep credentials out of Helm values. For a private
registry, supply `imagePullSecrets` as a list of `{name: ...}` entries.

```sh
helm upgrade --install storage deploy/kooler -n storage \
  -f deploy/kooler/values-small.yaml --set-string image="$IMAGE" \
  --wait --timeout 10m
```

For a **new** installation on replicated storage, set `CSI_CLASS` to your
verified class and use this command instead:

```sh
helm upgrade --install storage deploy/kooler -n storage \
  -f deploy/kooler/values-replicated.yaml --set-string image="$IMAGE" \
  --set-string storageClass="$CSI_CLASS" --wait --timeout 35m
```

The endpoint is `http://storage.storage.svc:9000` within the cluster.
Use a private network with a trusted TLS proxy, preserving the original host,
path and query for SigV4. To reach the local console temporarily:

```sh
kubectl -n storage port-forward svc/storage 9000:9000
# Open http://127.0.0.1:9000/.kooler/
```

The chart fixes `KOOLER_DATA`, `KOOLER_BIND`, `KOOLER_PORT`, `KOOLER_WORKERS`
and `KOOLER_SHUTDOWN_SECONDS` in the pod. Set `encryptionSecret` to a Secret
with a `key` entry containing exactly 32 raw bytes for encrypted storage.
Back up that key separately. Enabling `maintenance` or `replication` adds
containers with the same resource requests and Secret. `replication` is the
optional S3 mirror sender and requires `KOOLER_PEERS`. Leave it disabled for
CSI replication. Restart the StatefulSet after changing Secret values.

## Recovery and upgrades

The replicated profile has one active writer. Expect downtime while Kubernetes
replaces the pod and the CSI driver attaches the volume. It provides no
continuous service guarantee. Never force-delete a pod on an unreachable node
until the old node has been independently fenced. Validate node loss, volume
reattachment, and recovery time on your actual infrastructure before relying
on failover.

The replicated profile's disruption budget blocks voluntary eviction of the
only writer. For a planned drain, arrange a maintenance window, temporarily
disable `podDisruptionBudget`, drain, confirm the replacement is Ready, then
restore the budget. Rolling updates still interrupt service. A startup probe
allows 30 minutes for catalog recovery. Readiness checks local storage.

Helm uninstall retains the PVC (`data-storage-0` for release `storage`).
Reinstall with the same release, namespace and claim configuration to reuse
it. Changing storage class or access mode requires a migration to a new
claim; take and verify an independent backup first. Retention and replication
do not protect against accidental deletion of data inside the volume.

## Tests

`make chart-test` requires Helm, kubeconform and uv. `make kubernetes-test`
also requires Docker, kind, kubectl and the build toolchain. It creates a
temporary single-node cluster, writes two object versions, replaces the pod,
reads both versions, checks claim retention after uninstall and deletes the
cluster. It does not simulate CSI node fencing.
