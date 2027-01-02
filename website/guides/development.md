# Build from source

For v0.25.0, use Blood 0.0.30 and the OpenSSL 3 development headers
(`libssl-dev` on Ubuntu 24.04). Linux amd64 needs Clang 16 or later.
On ARM64, use upstream Clang 18+ or Apple Clang 17+. On Debian 12 ARM64,
install `clang-19` and `lld-19`. If you build v0.18.1 from source, use
its pinned Blood 0.0.28 instead.

With Blood installed, run these commands from the checkout. The package
pin selects the compiler without changing your default toolchain.

```sh
blood toolchain install 0.0.30
blood pkg fetch
blood --frozen check
blood build --release -o kooler
export KOOLER_ACCESS_KEY=local
export KOOLER_SECRET_KEY="$(openssl rand -hex 32)"
./kooler serve
```

If Blood warns about Clang 23.1.3, use Clang 23.1.8 or later, or set
`BLOOD_CC` to an unaffected driver for your target. For local testing with
23.1.3, `blood build --release --opt 1 -o kooler` avoids the affected
optimization levels.

The binary listens on `127.0.0.1:9000` and writes to `./data` by default.
Give each standalone server its own data directory. To try a local image,
run `make image` and `KOOLER_IMAGE=kooler:local docker compose up -d --wait`.
Review the [storage upgrade notes](OPERATIONS.md#multipart-storage-upgrade)
before using an existing volume. For deployments, pin the registry digest
from the [release checklist](ROADMAP.md#1-release-verification).

## Linux release archives

Since v0.10.0, `make package-linux` builds an archive for the host architecture
in `dist/`. It includes `kooler`, the console, README and license. The
binary uses the host's glibc and OpenSSL 3. CI builds on Ubuntu 24.04
with separate amd64 and arm64 runners. The release workflow checks the
extracted version and runs the S3 image smoke test on both architectures.

Download the matching `.tar.gz` and `.tar.gz.sha256` from the same
[GitHub release](https://github.com/kool-dev/kooler/releases/tag/v0.25.0).
For example, on Linux amd64 (use `arm64` on AArch64):

```sh
sha256sum --check kooler-0.25.0-linux-amd64.tar.gz.sha256
tar -xzf kooler-0.25.0-linux-amd64.tar.gz
cd kooler-0.25.0-linux-amd64
./kooler --version
```

Run `./kooler serve` from the extracted directory with the credentials
above. Set `KOOLER_UI` to the absolute path of `console/` if you move
the executable. The v0.9.0 release has only a Helm chart.

## macOS on Apple Silicon

Since v0.11.0, `kooler serve` runs natively on Apple Silicon. Cluster commands
require Linux.

Install Homebrew OpenSSL in the standard `/opt/homebrew` prefix. Download
the `macos-arm64` archive and its `.sha256` file from the
[GitHub release](https://github.com/kool-dev/kooler/releases/tag/v0.25.0)
into an empty directory, then run:

```sh
brew install openssl
shasum -a 256 --check kooler-*-macos-arm64.tar.gz.sha256
tar -xzf kooler-*-macos-arm64.tar.gz
cd kooler-*-macos-arm64/
cat RUNTIME.txt
export KOOLER_ACCESS_KEY=local
export KOOLER_SECRET_KEY="$(openssl rand -hex 32)"
./kooler serve
```

The archive uses Homebrew's shared libraries. `RUNTIME.txt` lists the
paths the executable expects. The first verified build uses `openssl@4`.
These builds have an ad hoc signature and no Apple notarization. If macOS
blocks a downloaded executable, build `main` with Blood 0.0.30,
Apple Clang 17+ and Homebrew OpenSSL: run `blood pkg fetch`,
then `make package-macos`. The archive and checksum appear in `dist/`.

CI tests signed requests, multipart uploads, TLS, backup recovery and
worker shutdown on macOS 15. After extraction it repeats the shutdown
and supervisor crash tests. These tests cover process crashes. They
do not establish durability under physical power loss.

## Source layout

On `main`, the sources are in `src/`:

| Folder | What it holds |
| --- | --- |
| `src/` | `main.blood`, with the entry point and request routing |
| `src/server/` | Listener, workers, chunked uploads and admin endpoints |
| `src/auth/` | Request signatures, scoped keys, policies, ACLs and public access |
| `src/buckets/` | Bucket settings such as CORS, lifecycle, logging, notifications and websites |
| `src/objects/` | Object reads and writes, listing, multipart uploads, versions and locks |
| `src/storage/` | Files on disk, the SQLite catalog, encryption, shards and maintenance |
| `src/cluster/` | Helix journal adapter, voter streams, cluster backups and replication between voters |
| `src/replication/` | Replication to other S3 servers, and repair |
| `src/native/` | C sources |

All folders share `namespace kooler`. Unit tests sit beside the code in
`*_tests.blood` files; `tests/` holds the integration suites.

## Native dependencies on main

Blood handles S3 requests, Raft messages, file transfers between voters
and [signed replication and repair requests](src/replication/transport.blood).
The [Blood socket code](src/server/sockets.blood) resolves names, opens connections,
relays signed S3 requests and handles partial TLS reads and writes. Plain
HTTP mirrors use Blood's `std.sys.Net` directly. Kooler uses Blood's
`std.sys.Random` for IDs and election timing. On Linux it gets random
bytes from the operating system.
The `bsqlite` package reads and writes each local catalog. Blood selects
[TLS credentials and socket deadlines](src/server/transport_config.blood),
sets the data directory and epoch for each HA child, and chooses the
storage key file. The [storage engine](src/storage/engine.blood) uses
`Fs.link_os` to pin immutable files. It accepts an existing destination
only when both paths identify the same file.

On `main`, [process supervision](src/server/process.blood) uses Blood's
`std.sys.wait_no_reap` to check for exits without releasing a PID and
`std.sys.ProcSys.wait` and `std.sys.wait_exit` to collect and decode
the status. `std.sys.Clock` supplies
monotonic deadlines. `std.os.Libc` handles interruptible polling and
listener shutdown. Kooler ignores `SIGPIPE` once at startup.

Four C files remain. None reads environment variables.

| File | What it handles |
| --- | --- |
| [channel.c](src/native/channel.c) | Fork and exec with parent-death protection and descriptor cleanup, socket options, OpenSSL sessions, certificate checks and individual TLS reads and writes |
| [native.c](src/native/native.c) | Worker fork and parent-death protection, HA page policy, SIGINT and SIGTERM handlers, shared counters, free space, file permissions and incremental OpenSSL MD5 for ETags |
| [storage_crypto.c](src/native/storage_crypto.c) | Loading the storage key and calling OpenSSL for random salts, HMAC-SHA256 and AES-256-GCM |
| [tls.c](src/native/tls.c) | OpenSSL sessions for S3 workers and certificate checks for the local health probe |

Blood's `std.sync.Atomic` supports threads. Kooler needs the same
counter storage in separate processes after `fork`, so it keeps the
atomic counters and drain flag in a shared anonymous mapping.
The signal handlers set a flag without changing signal masks across
fork and exec. Blood's process launcher cannot yet request the Linux
parent-death signal that stops orphaned workers. On macOS each worker
has a native thread that watches the supervisor's pipes for closure.

Kooler links OpenSSL directly. Blood's AWS-LC TLS
backend supports TLS 1.3 clients and servers, but the [release notes](https://github.com/anomalyco/blood/releases/tag/v0.0.30)
flag the bindings as unaudited.

CI reads the compiler version from `package.blood` and verifies each
archive against [tools/blood.sha256](tools/blood.sha256). When upgrading,
update the three checksums from the upstream release, run `blood pkg update`
and commit `package.lock` with the pin.

## Verify

See the [standalone and three-voter benchmarks](benchmarks/README.md) for
memory, CPU, throughput and request latency. Run `make benchmark` on Linux
to measure a local build with disposable Docker volumes. On `main`,
`make benchmark BENCH_ARGS="--encrypted"` uses a temporary 32-byte key
and checks the AES256 response header on every GET.
To compare with an existing local Docker image, add `--compare IMAGE`
and use an even number of trials. The driver switches the order each
round. With two baseline images, use six trials to cover every ordering.

For [1 MiB GET comparisons](benchmarks/README.md#standalone-1-mib-reads)
on `main`, measure both the published port and the container's bridge
address. On our Linux host the same Kooler build had a boto3 p95 of
63 ms through the published port and 8.2 ms on the bridge.

```sh
make test          # Blood tests, AWS CLI v2, boto3 and system tests; needs uv
make js-test       # AWS SDK v3; needs Node 24+ and npm
make console-test  # Playwright; needs Chromium on PATH or installed by Playwright
make image
make ha-test       # same image, disposable four-node kind cluster
KOOLER_PARTITION_ROUNDS=3 make ha-test  # repeat the 30-second partition three times
make power-test    # power loss and full disks in a disposable Linux guest
uv run --with boto3 python tests/publication_fault_test.py  # failed journal calls; needs make image
uv run --with boto3 python tests/leader_fault_test.py       # lost replies, full disk and replay failures
uv run --with boto3 python tests/verified_read_test.py      # damaged leader and lagging follower
python tests/cluster_scrub_test.py                           # donor validation and offline repair
python3 tests/docker_test.py
uv run --with boto3 python tests/load.py --objects 10000
uv run --with boto3 python tests/large_test.py  # requires 10 GiB free
composer install --working-dir=tests/php --no-plugins --no-scripts
uv run --with boto3 python tests/clients.py go php rclone terraform
# Set S3_TESTS to the Ceph s3-tests checkout pinned in .github/workflows/conformance.yml
uv run --with boto3 python tests/clients.py ceph  # 288 selected cases, tests/ceph.txt
```

On Linux amd64, `bash tools/ci-clients.sh` also runs the AWS CLI, DuckDB
and restic checks. Install AWS CLI v2, Composer, PHP, uv, unzip and bzip2
first. The script verifies downloaded binaries against pinned SHA-256
digests. It uses a temporary local S3 server with test credentials.

### Test the Helix integration

In v0.25.0, `blood pkg fetch` downloads `helixlog` from the Helix v0.14.0
tag. `package.lock` pins the commit and source hash. The package needs only
clock and random capabilities. Kooler supplies disk and network access.
You can build from a clean checkout without a sibling Helix directory.

Before changing the pin, save the old Docker image as `kooler:pre-helix`.
Build the new image with `make image`, then run:

```sh
uv run --with boto3==1.45.9 python tests/durability.py --previous kooler:pre-helix
uv run --with boto3==1.45.9 python tests/benchmark.py --mode ha --compare kooler:pre-helix --requests 16 --trials 4
```

The first command replaces voters one at a time, including a rollback.
The second alternates the two images on fresh volumes and checks every
download. Run the benchmark separately from fault injection.

On `main`, add `--profile` to measure the time to the first matching
follower reply (`pair_append.first`) and the remaining wait for both
results (`pair_append.wait`). The report uses milliseconds. A later
reply with a higher term disqualifies the pair. Use `--tmpfs` only to
isolate disk latency: stopping a container destroys the voter data.

`uv run --with boto3==1.45.9 python tests/restart_bench.py` measures
Docker startup, gateway readiness and catalog recovery across eight
full restarts. It checks every acknowledged encrypted version after
each restart.

### Exercise encrypted storage across restarts

For v0.25.0, run these from a Linux checkout with local Docker and readable
cgroup v2 counters. Use a filesystem with room for every version and
all three replicas. Each command creates and removes its own test stores.

```sh
make soak SOAK_ARGS="--seconds 180 --seed 240"
make soak SOAK_ARGS="--seconds 180 --seed 240 --ha"
```

Four clients overwrite keys and check full reads, ranges, HEAD and listings.
After the timed phase the test syncs the acknowledged version IDs and
hashes outside the stores, kills every container and checks each version
after restart. It prints a JSON summary. The time limit covers the load
phase only. `--pause-ms` sets the delay between requests per client.
The S3 conformance workflow runs a 20-second sample per mode. Select
`soak` when dispatching it manually for 30 minutes with a 500 ms pause.
Use `tests/durability.py` for crashes during writes. Neither test cuts
power to the host.

Each client has its own connection pool with SDK retries disabled. During
development, a shared pool saw intermittent disconnects on standalone
GET and LIST. Separate pools passed a three-minute run. The cause of
the shared-pool disconnects remains open. Use `--shared-pool` to exercise
that configuration.

For the Kubernetes metadata restore test, install Velero CLI 1.19.0
alongside KinD, Helm and kubectl, then run
`uv run --with boto3 python tests/kubernetes_test.py --velero`.
The disposable cluster needs access to the Velero and AWS plugin images.

The suite uses temporary storage, credentials and local ports. It exercises
concurrent writes, stale reads, a worker crash during overwrite, restart,
corruption detection, a 136 MiB multipart transfer, replica downtime and
client interoperability. The GitHub Actions workflow repeats these checks on Linux.

### Security checks

Since v0.18.1, `make s3-test` checks HTTP framing, private responses and
reads from damaged encrypted objects. Run `make native-test` on Linux
with Clang 16+, its sanitizer runtimes and OpenSSL headers. It analyzes
the C sources and tests storage encryption under AddressSanitizer and
UndefinedBehaviorSanitizer.

To repeat the library scan on Ubuntu 24.04 with Docker:

```sh
make build
python3 tools/rootfs.py --dpkg
make security-scan
```

The scan fails on high or critical vulnerabilities with an available
fix. The Linux release builds use `make image ROOTFS_FLAGS=--dpkg` to
include package versions in the scratch image. Plain `make image`
works without `dpkg` and omits the package records.

On pull requests, pushes to `main` and Mondays, CI also scans Git
history with Gitleaks, workflows with zizmor and the Helm chart with
Trivy. Dependabot checks GitHub Actions weekly and npm packages monthly.

### Recover a failed image upload

On `main`, if GHCR rejects a push after both Linux builds and the macOS
build succeeded, retry the failed job first. If the versioned image is
still absent, use the numeric run ID of the failed tag workflow:

```sh
gh workflow run recover-image.yml --ref main -f run="$RUN_ID"
```

The workflow checks the annotated tag against the original commit,
downloads the original image archives, and uses Skopeo to push each
architecture. It refuses to replace an existing versioned image. It then
publishes the Helm chart and attaches the native archives and checksums.
If a later step fails, rerun only the failed jobs on that recovery run.
Keep the original tag in place.

After the recovery workflow succeeds, reconcile `latest` with the highest
published stable release:

```sh
gh workflow run image.yml --ref main -f promote_latest=true
```

Check anonymous pulls for both architectures and compare the chart from
the public Helm repository with the release asset.

### Guest power loss

On Linux amd64, `make power-test` builds a separate Debian test image
with QEMU. It uses software emulation and needs no KVM device or
privileged container. The test runs with Docker networking disabled.
Each of the three voters and the standalone server gets its own 256 MiB
ext4 disk. On `main`, the test generates a disposable 32-byte storage
key outside those disks and uses it on every boot. The disks and key
survive guest resets and disappear when the test container exits.

On `main`, run `KOOLER_POWER_STALL=1 make power-test` to pause both
followers twice for 950 ms during each checkpoint setup. This exceeds
the 600 ms peer timeout. The leader can retry a missed heartbeat round
while the original PUT waits. On every setup `503`, including a second
failure, the driver prints each voter's term, last index and commit index.

In either mode, the driver can retry one setup PUT per checkpoint after
`ServiceUnavailable`. All voters must still be in the original term,
with no log entry beyond the last acknowledged write. The same leader
must confirm quorum and its durable state must match the expected state.
The driver checks the exact log position before triggering each failure.
It never retries the writes that trigger power loss or disk exhaustion.

The driver stops the leader while it links files into checkpoint 128 and
kills QEMU before the checkpoint is published. On reboot it starts the
former leader alone and checks that it refuses GET, PUT and DELETE. Once
the voters have quorum, it compares the version IDs and bytes with the
client's records. It cuts guest power again after a successful overwrite
and repeats the checks. SQLite's integrity check, current keys, version
IDs, encryption flags, sizes, quota usage and pending writes must agree
with the recovered objects on each volume.

The same guest exercises two disk failures on `main`:

1. Leave 512 KiB free on each follower and overwrite a versioned object
   with 2 MiB. Check that both Raft transfers stopped partway through,
   neither follower sealed the entry and the client received no success.
   Free the space and start the followers first so they elect a leader
   from their common prefix. Rejoin the old leader and verify every version.
2. Pause the leader while it links a new checkpoint, fill its disk and
   resume it. The commit must survive even though the checkpoint failed
   and the client lost the reply. Free the space, restart all voters and
   write another version. Each voter must advance its own checkpoint and
   apply the same committed history.

The final phase advances the guest clock and the test client's signing
clock by three days. It pauses the leader after the first lifecycle
batch and lets the successor expire old versions and abort stale uploads.
After another boot with cleanup disabled, the driver checks that every
voter applied the changes. It reads each retained version and completes
the surviving uploads to verify their bytes. The host clock never changes.
