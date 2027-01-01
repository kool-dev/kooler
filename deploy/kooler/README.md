# Kooler on Kubernetes

Each release creates an internal S3 Service and a StatefulSet with one permanent
claim per pod by default. `mode: single` runs one server. `mode: ha` runs exactly three
Raft voters. Never manually scale the StatefulSet or switch modes on an existing
claim. Use a fresh release and migrate through the S3 API.

| Mode | Values | Workers | Volume |
| --- | --- | ---: | --- |
| Standalone | `values-small.yaml` | 2 | 10 GiB, ReadWriteOnce |
| Standalone | defaults | 4 | 100 GiB, ReadWriteOnce |
| Standalone | `values-replicated.yaml` | 8 | 100 GiB, ReadWriteOncePod |
| Cluster | `values-ha.yaml` | 4 on leader | 3 × 100 GiB, ReadWriteOnce |

Choose `values-ha.yaml` for automatic failover. The chart sets the voter
count to three. Raft handles replication
and leader elections. Leave `replication` off: that setting starts a
standalone mirror sender. `storageMode` controls how a single server
attaches its volume. A local volume ties recovery to its node.

For storage-managed redundancy, use the standalone CSI profile with an existing block
StorageClass that replicates across the failure domains you need. The driver
must support ReadWriteOncePod, durable flushes, exclusive attachment and safe
detach on node loss. Use a Linux filesystem such as ext4 or XFS. Kubernetes
1.29+ is required for this profile. The chart cannot verify a driver's replication
policy or fencing guarantees. Do not use an ordinary shared network filesystem
for the SQLite WAL.

## Install

The [Helm repository](https://kool-dev.github.io/kooler/) publishes each chart
with its matching image. Version 0.24.0 supports Linux amd64 and arm64.
To use the profiles and commands below
without cloning the repository, download the chart into an empty directory:

```sh
helm repo add kooler https://kool-dev.github.io/kooler/
helm repo update kooler
helm search repo kooler/kooler --versions
mkdir -p deploy
helm pull kooler/kooler --version 0.24.0 --untar --untardir deploy
```

For a standalone install you can also use `kooler/kooler --version 0.24.0`
directly in place of `deploy/kooler`. The repository package defaults to
the versioned GHCR image. The source checkout defaults to `kooler:local`
for kind development.

Use the public `ghcr.io/kool-dev/kooler:0.24.0` image.
To run a local build, run `make image` and publish `kooler:local` to a
registry the cluster can reach. Create the namespace and provision a Secret named
`kooler-credentials` with `KOOLER_ACCESS_KEY` and `KOOLER_SECRET_KEY` using
your secret manager. Keep credentials out of Helm values. For a private
registry, supply `imagePullSecrets` as a list of `{name: ...}` entries.

For example, set `IMAGE=ghcr.io/kool-dev/kooler:0.24.0`
or pin the digest returned by the registry. For private images, create a
`ghcr` image pull Secret in `storage` with a read-only package token and add
`--set-string 'imagePullSecrets[0].name=ghcr'` to the installation command.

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
On `main`, to [serve a static website](https://kool-dev.github.io/kooler/hosting/),
set `KOOLER_WEBSITE=pages.example.test/site-example` in the existing
credentials Secret. Restart the pods one at a time so all voters load the
same mapping. Expose only the exact website hostname through a TLS proxy.
Keep the Service private and block `/.kooler/` on the public route.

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
On `main`, use [filtered peer settings](https://kool-dev.github.io/kooler/replication/)
in that Secret for prefix-based delivery.

On `main`, [UpdateObjectEncryption](https://kool-dev.github.io/kooler/operations/#change-an-object-encryption-key)
requires `encryptionSecret` and `objectKeysSecret`. The second Secret
contains one entry per local key, named `<sha256-of-arn>.key`, with
32 raw bytes per entry. The chart mounts it read-only at `/run/kooler-keys`
and sets `KOOLER_KMS_KEY_DIR`. Upgrade every voter and confirm the new
files are mounted before using an ARN. Keep old entries for retained
versions and backups. Supply both Secrets when restoring a cluster.

## Check replay before maintenance (v0.16.0 and later)

For an HA release named `storage`, run
`kubectl exec storage-0 -- /kooler cluster-recovery`. Pause writes and
confirm all three voters report `current` at the same commit before
stopping another pod. If one is unavailable, keep both survivors online
and [check recovery](https://kool-dev.github.io/kooler/operations/#check-ha-recovery-on-main).

## Optional cold volume per pod (v0.15.0 and later)

For a fresh install with the matching chart and image, add these values
to the chosen profile. Adjust the size and StorageClass for your cluster:

```yaml
storage: 1Ti
storageClass: ssd
coldStorage: 8Ti
coldStorageClass: archive
```

`coldStorage` defaults to `""` (disabled). A size adds a separate writable
PVC at `/cold` alongside `/data`. The chart sets `KOOLER_COLD_DIR=/cold`
on the server, each voter and any maintenance or replication sidecars.
Leave this variable out of the credentials Secret. `storage` and
`storageClass` still configure `/data`. An empty `coldStorageClass` inherits
`storageClass`, or uses the cluster default if both are empty. Both classes
must support the profile's access mode and attach to the same node.

Standalone gets two claims. HA gets six: each voter has its own pair,
for example `data-storage-0` and `cold-storage-0`. Never share a cold
claim across pods or use it for `/backup`. Enable standalone `maintenance`
to move eligible versions. For HA, run a [placement pass on one follower
at a time](https://kool-dev.github.io/kooler/operations/#local-storage-tiers).
Since v0.22.0, `cluster-tier-live` runs inside a caught-up follower pod. Check
all three voters with `cluster-recovery` before and after each pass.
Size each HA data volume for the full store, including recovery.

**Migration and rollback:** Kubernetes makes StatefulSet claim templates
immutable. To add or remove the cold volume, use a new Helm release with
fresh claims and, for HA, a new peer Secret. Verify an independent backup,
pause writes and migrate through S3. Check object digests, required versions,
archive restores and bucket settings before switching traffic. Keep the
original release and claims intact. Before new writes, you can switch back
to the original release. After new writes, pause clients and reconcile
changes first. Avoid `helm rollback` across layouts or downgrading to an
image that cannot read the cold data. Back up and recover both claims
together for each ordinal.

## Three-voter HA

Use Kubernetes 1.32+ with three schedulable Linux nodes and a StorageClass
providing durable independent filesystems, preferably with `WaitForFirstConsumer`.
Use the same image as single-node mode. Set `IMAGE` to its immutable
registry reference. Provision the namespace and credentials
as above. Create a unique self-signed peer identity per cluster. All three
voters must share this Secret. Protect the private key like a root credential.

```sh
(
  set -eu
  umask 077
  dir=$(mktemp -d)
  trap 'rm -rf "$dir"' EXIT
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
    -nodes -days 365 -subj /CN=kooler-peer -addext subjectAltName=DNS:kooler-peer \
    -keyout "$dir/key" -out "$dir/cert"
  kubectl -n storage create secret tls kooler-peer --key="$dir/key" --cert="$dir/cert"
)

# Fresh empty PVCs only. Run both steps before sending traffic.
helm install storage deploy/kooler -n storage -f deploy/kooler/values-ha.yaml \
  --set-string image="$IMAGE" --set bootstrap=true --wait --timeout 15m
helm upgrade storage deploy/kooler -n storage --reuse-values \
  --set bootstrap=false --wait --timeout 15m
```

The second step disables initialization on empty replacement volumes and
rolls the pods. Keep `bootstrap=false` for all future upgrades and restarts.
Never roll back to a bootstrap-enabled revision. Losing one node temporarily
allows the other two to continue. Reattach the original volume for a transient
failure. For permanent loss, follow [Replace one lost HA volume](#replace-one-lost-ha-volume).
Automated membership changes and rebalancing are unsupported.

**Migrating from chart 0.5.0 HA:** The native Blood implementation uses a
different log format. It refuses the old `raft.db` volumes. Keep the old
release and its original image available, deploy a new release with fresh
PVCs and a distinct peer Secret, quiesce writes, and migrate through S3.
Check object digests, metadata, bucket settings and any required history
before switching traffic. A simple current-object copy omits old versions
and pending uploads. Retain independent backups of the original volumes.
Standalone volume formats are unchanged.

The headless Service publishes peer DNS names before readiness. Allow pod
traffic on TCP 9001 (Raft) and 9002 (forwarding) only between voters.
Since v0.18.0, `haScrubSeconds: 86400` enables a daily integrity scan on
each HA voter. The default is `0` (disabled). Choose an interval that
leaves enough disk bandwidth for client requests. Check voter logs for
failures. Stop the affected voter before attempting `cluster-repair`
and keep the other two running.

In v0.12.0, `haChunks: true` also requires private TCP 9003 between voters
for [resumable transfers and multipart reuse](../../OPERATIONS.md#resumable-ha-transfers).
Upgrade every voter before enabling it. The default is `false`.
With this option, a temporary sender can copy complete chunks to peers
while a PUT or part upload is still arriving. Allow room for one partial
file on each voter and an extra sender process on the leader.
All three ports use mutual TLS. Plan coordinated certificate replacement before expiry;
live rotation is unsupported. Only expose port 9000 through a trusted TLS
proxy. Every pod accepts S3 requests and forwards them to the elected leader,
preserving Host and the signed request URI. `GET /.kooler/ready` requires
leader quorum and a successful staging check. It reports `X-Kooler-Leader`
and `X-Kooler-Term`. Two pods must remain available during voluntary eviction.

`kooler cluster` uses Blood for elections, voting, log matching, majority
commit, checkpoint installation and request routing. Linux and OpenSSL
bindings handle process supervision, sockets, TLS and bounded file transfers.
The same executable runs the gateway workers and the elected storage engine.
The gateway resolves the leader for each new S3 request; HA closes client
connections after each response. Standalone connections support keep-alive.
On `main`, a gateway that loses the leader after a complete `100 Continue`
can still send a final `503 ServiceUnavailable`. It never resubmits the
upload. Once the final response starts, a disconnect ends the stream.

The leader verifies a majority for reads. It serializes mutations, journals
changed paths and streams their stored bytes directly to peers after local
staging. On `main`, when both followers are current, the leader sends the
same entry to both concurrently. It checks both replies for newer terms
before counting votes. A successful mutation response requires a durable majority.
Interrupted transfers or a `503` may leave the client uncertain whether a
commit succeeded. Check the object before retrying. Bucket settings, versions,
delete markers and pending multipart uploads participate in replication.

Each voter compacts its committed log every 128 entries. A returning
voter that has missed the retained log receives a full checkpoint. Inspect
the durable state of a voter with:

```sh
kubectl -n storage exec storage-0 -- /kooler cluster-status
```

`base` is the checkpoint index, `last` the last local log index and `commit`
the highest locally known committed index. Compare voters after writes settle.
The command reads local disk; it does not establish quorum.

**Capacity and limitations:** Use a filesystem with durable flushes, hard
links and atomic rename. Each voter holds a full copy. The leader pins immutable
payload files with hard links and copies mutable control files. Allow space
for staged transfers, overwritten generations retained until compaction and
incoming checkpoints. Election recovery rebuilds the working tree and SQLite
index. Checkpoint and recovery memory depend on the number of stored paths.
Slow peers, serial catch-up and compaction can delay heartbeats, block requests
and cause elections under heavy load.

HA requires the same
credentials and optional encryption key on every voter. It does not support
standalone user files, the maintenance and mirror
sidecars or direct server TLS. Omit `KOOLER_PEERS`,
`KOOLER_WRITE_QUORUM`, `KOOLER_TLS_CERT` and `KOOLER_TLS_KEY`. Keep independent
backups. Do not run standalone storage commands against `/data`, `/data/.work`
or `/data/.raft`.

### External S3 copies

On `main`, put `KOOLER_HA_PEERS` in `existingSecret` for all voters.
Use [filtered peers](https://kool-dev.github.io/kooler/replication/) and
leave `replication: false`. The leader starts one extra process, so set
`workers` to 127 or fewer. Before changing routes or restoring a backup,
review [pending deliveries](https://kool-dev.github.io/kooler/operations/#external-copies-from-ha).

### Prometheus storage metrics

On `main`, add a random `KOOLER_METRICS_TOKEN` to the Secret named by
`existingSecret`. To expose bucket names and counts, also set
`KOOLER_METRICS_BUCKETS` to `"1"`. Restart the pods one at a time to
pick up Secret changes. Give Prometheus a separate Secret containing
only the token. Never mount the S3 administrator credentials into Prometheus.

For release `storage` in namespace `storage`, use the single target
`storage.storage.svc:9000` with path `/.kooler/metrics` and bearer
authentication. In HA, requests reach the current leader. Monitor each
PVC separately with `kubelet_volume_stats_available_bytes` where the
storage driver supports it. See [storage usage](../../OPERATIONS.md#storage-usage)
for the Grafana dashboard, quota query and accounting limits.

### Background archive restores

In v0.12.0, set `restoreSeconds: 10` for standalone or HA to schedule new
[archive restores](../../OPERATIONS.md#restore-an-archived-object) after
10 seconds for Standard, 20 for Bulk or 5 for Expedited. Clients can
[upgrade pending jobs](../../OPERATIONS.md#speed-up-a-pending-restore).
The chart accepts `0` (immediate, the default) or
`1`–`86400` and sets `KOOLER_RESTORE_SECONDS` on the serving container.
Upgrade every voter before enabling this option. Jobs survive pod replacement
with the original PVC and resume on a new leader. They run independently
of `maintenance` and `haExpirySeconds`. Drain pending jobs before downgrading.

### HA lifecycle cleanup

The chart and binary on `main` support automatic expiration and storage
class transitions. The `0.9.0`
image only stores rules. Upgrade all voters with cleanup disabled, verify
a backup and review existing rules before enabling it. **Past expiration
dates can delete unversioned data on the first scan.**

Set `haExpirySeconds: 3600` in your HA values file for an hour between
completed scans. The default `0` disables cleanup. The chart accepts 1–86400
seconds and sets `KOOLER_HA_EXPIRY_SECONDS` on each voter. Leave `maintenance`
off. Keep cleanup disabled during restore until you verify the restored data.

On `main`, this interval also controls [Intelligent-Tiering archive scans](../../OPERATIONS.md#intelligent-tiering-configurations).
Set a positive interval to deliver `s3:ObjectRestore:Delete` for expired
restore windows. Access ends at the deadline even with scans disabled.
The same scans emit [lifecycle expiration and transition events](https://kool-dev.github.io/kooler/notifications/#track-lifecycle-changes)
on `main`. Upgrade all voters before adding these subscriptions. Pending
deliveries survive leadership changes and continue if you disable scans.
Review enabled rules before upgrading. The first scan uses modification
time for versions with no recorded access. Older voters cannot enforce
archive status, so finish the rollout before enabling scans.

On `main`, upgrade all voters before saving a lifecycle configuration
with `varies_by_storage_class`. The leader applies the [transition size
mode](../../OPERATIONS.md#storage-class-transitions) stored with the bucket
rules. No Helm setting is required. Check the mode after restoring a
backup before enabling scans.

The leader starts a fresh scan after election. It checks up to 16 object or
upload names per batch under the write lock, rereads rules and retention,
and commits changes through Raft. An interrupted scan starts over on the
next leader. Look for `lifecycle_expired=` in the leader logs. The count
includes removed versions, aborted uploads and new delete markers.
`lifecycle_transitioned=` counts versions that changed S3 storage class.
Each transition rewrites the object and replicates it through Raft. Budget
space for staging and watch write latency during scans. All classes use
the same PVCs and keep the same number of replicas.

The interval is a delay between scans. Large buckets, deep version histories
and busy workers can delay expiration. The leader holds a bucket's filenames
in memory and may inspect all versions of a key in one batch. Archiving a
large object can also take time to replicate. Measure request latency with
your data before enabling frequent scans.

## Online HA backups

Set `backupClaim` to a dedicated existing ReadWriteMany PVC in the release
namespace. All three voters mount it at `/backup`. Use a trusted filesystem
that supports shared advisory locks, atomic directory rename and durable
flushes. Restrict access to the backup volume. Keep an independent immutable
copy, the printed SHA-256 digest and the encryption key in separate storage.

Find the leader using `X-Kooler-Leader` on `/.kooler/ready`. Run the export
on that pod, using a new bucket-style name for each backup:

```sh
kubectl -n storage exec "$LEADER" -- /kooler cluster-backup nightly-001
# Record the sha256 value printed after verification.
kubectl -n storage exec storage-0 -- /kooler cluster-verify nightly-001 "$SHA256"
```

The backup process obtains a quorum-confirmed commit index, then pins its
immutable files on the leader with hard links. It copies and verifies the
data while the cluster serves requests. An election after pinning leaves
the copy valid if the exporting process survives. If compaction wins the
race to pin files, retry on the current leader. Allow local space for old
generations during the export. Failed exports may leave `NAME.partial` on
the backup volume. Remove it only after confirming the exporter has stopped.
The next export on that pod clears any abandoned local pins.

The HA format includes bucket settings, versions, delete markers, tags and
incomplete multipart uploads. Encrypted data stays encrypted. The export
checks payloads and compares source and copy digests. `cluster-verify`
checks the saved tree against the supplied digest and checks the storage
key. These backups exclude credentials and live Raft voting state.

### Restore to a fresh HA release

Prepare a distinct release name, three empty claims, fresh peer TLS
credentials and the original storage encryption key. Supply the trusted
digest separately. The backup mount is read-only during bootstrap.

```sh
helm install recovery deploy/kooler -n storage -f deploy/kooler/values-ha.yaml \
  --set-string image="$IMAGE" --set peerSecret=recovery-peer,encryptionSecret=kooler-sse \
  --set bootstrap=true,backupClaim=vault --set-string restore="nightly-001:$SHA256" \
  --wait --timeout 1h
helm upgrade recovery deploy/kooler -n storage --reuse-values \
  --set bootstrap=false,restore=,backupClaim= --wait --timeout 30m
```

Each voter verifies its copy before publishing a new initial checkpoint.
The digest identifies the restored group in `cluster-status`. Confirm all
three voters agree, then check known versions and bucket settings over S3.
Fence the original cluster before directing writers to the restored one.
Omit `encryptionSecret` for a plaintext backup. The standalone `restore`
command uses a different snapshot format.

## Replace one lost HA volume

This procedure replaces one ordinal in a fixed three-voter
group. It requires **both current surviving claims** and a maintenance window.
For two lost claims, a suspected rollback of either survivor, or missing
encryption keys, stop. This procedure cannot reconstruct a lost majority.
Use independently verified backups. Never clone a pending or existing voter.

1. Fence the lost machine and its disk through the infrastructure provider.
   Ensure it cannot restart or obtain new Secrets. Stop automated rollbacks
   and reconciliation during maintenance. Preserve both surviving PVCs,
   their names and the encryption Secret. Verify `bootstrap=false` and
   confirm reads and writes through the surviving quorum. For upgrades
   from 0.6.0, first start the survivors on the new binary with the existing
   peer Secret and no replacement plan. Both must report the same nonempty
   `peer` fingerprint and `generation` and `learner=false` via `cluster-status`.
   A full stop may be necessary to upgrade a degraded StatefulSet.
2. Provision an **empty** claim for the lost ordinal with the same claim
   name. The StatefulSet can create it automatically when the old claim is
   absent. If the lost claim is still bound, stop the StatefulSet before
   removing that claim through your storage provider's recovery procedure.
   Verify the PVC UID has changed. Keep the old Helm values and start
   three pods. The empty member prints `pending=...` and exits without
   voting. A restart loop is expected until authorization.

Example for `storage-2` in namespace `storage`:

```sh
kubectl -n storage exec storage-0 -- /kooler cluster-status
kubectl -n storage exec storage-1 -- /kooler cluster-status
kubectl -n storage logs storage-2
```

3. Record `previous` from both survivors' `generation` (first replacement:
   `initial`) and `pending` from the fresh PVC, including its `2-` prefix.
   Create **a new certificate and key** using the installation recipe with
   a different Secret name, here `kooler-peer-next`. Never update the mounted
   Secret in place. Quiesce clients, stop all three pods and verify they
   have terminated before switching credentials:

```sh
previous=initial
pending='2-REPLACE_WITH_32_HEX_DIGITS_FROM_LOG'
kubectl -n storage scale sts/storage --replicas=0
kubectl -n storage wait --for=delete pod -l app.kubernetes.io/instance=storage --timeout=5m
helm upgrade storage deploy/kooler -n storage --reuse-values \
  --set bootstrap=false --set-string peerSecret=kooler-peer-next \
  --set-string replacement="$pending:$previous"
kubectl -n storage scale sts/storage --replicas=3
kubectl -n storage rollout status sts/storage --timeout=30m
for n in 0 1 2; do kubectl -n storage exec storage-$n -- /kooler cluster-status; done
```

4. Confirm all three report `generation` equal to `pending`, the same new
   `peer`, `learner=false`, and matching committed indices after writes
   settle. The replacement's `base` must cover the last acknowledged write.
   Verify known data and versions over S3 before resuming traffic. Retire
   the old peer Secret. **Keep the new `replacement` and `peerSecret`
   values on subsequent upgrades and restarts.** If interrupted, retry with
   the same claims, Secret and plan. Never roll back a partially applied plan.

The new member starts as a nonvoting learner. The two survivors must elect
a leader and commit an entry in its term. The learner receives a full
checkpoint, flushes the files and atomically records its voting state before
acknowledging installation. Allow space and time for the entire store on
the new claim. A failed transfer restarts from the beginning. A different
empty claim generates a different identity and cannot reuse this plan.
This assumes trusted voters and unmodified PVCs; the shared peer key does
not protect against a malicious member or restoration of stale disk clones.

## Single-server recovery and upgrades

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

Helm uninstall retains the PVCs (`data-storage-0` and, if enabled, `cold-storage-0` for release `storage`).
Reinstall with the same release, namespace and claim configuration to reuse
them. Changing storage class or access mode requires a migration to a new
claim; take and verify an independent backup first. Retention and replication
do not protect against accidental deletion of data inside the volume.

## Tests

`make ha-test` builds the standard image and runs a disposable kind cluster
with three workers. It checks encrypted checkpoint catch-up, pauses the leader
during a multipart upload, verifies a presigned URL after election, completes
the upload, checks minority read and write refusal, then verifies version
history, metadata and tags after a rolling Helm upgrade. It also deletes a
PVC, checks fencing and interrupted checkpoint recovery, forces the new
voter to lead and checks acknowledged data after a full restart.
On `main`, `KOOLER_PARTITION_ROUNDS` sets the number of 30-second
partitions in `make ha-test` (1–10, default 1). Each round isolates
the current leader during an upload, checks minority responses for
HTTP 503 and verifies every acknowledged version after the network heals.

`make chart-test` requires Helm, kubeconform and uv. `make kubernetes-test`
also requires Docker, kind, kubectl and the build toolchain. It creates a
temporary single-node cluster, writes two object versions, replaces the pod,
reads both versions, checks retention of both claims after uninstall and
deletes the cluster. On `main`, with `kooler:local` already built, run
`uv run --with boto3 python tests/kubernetes_test.py --ha` to check six
claims on three workers. These tests cover provisioning and pod replacement.
They do not exercise cold eviction or CSI node fencing.
