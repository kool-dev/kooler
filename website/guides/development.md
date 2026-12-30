# Build from source

On `main`, install Blood 0.0.26, Clang 16+ and the OpenSSL 3 and libcurl
development headers (`libssl-dev libcurl4-openssl-dev` on Ubuntu 24.04).
For v0.9.0, also install `libsqlite3-dev`.

```sh
blood pkg fetch
blood build --release -o kooler
export KOOLER_ACCESS_KEY=local
export KOOLER_SECRET_KEY="$(openssl rand -hex 32)"
./kooler serve
```

The binary listens on `127.0.0.1:9000` and writes to `./data` by default.
Give each standalone server its own data directory. To try a local image,
run `make image` and `KOOLER_IMAGE=kooler:local docker compose up -d --wait`.
Review the [storage upgrade notes](OPERATIONS.md#multipart-storage-upgrade)
before using an existing volume. For deployments, pin the registry digest
from the [release checklist](ROADMAP.md#1-release-verification).

## Native dependencies on main

Blood handles S3 requests, Raft messages and file transfers between voters.
The `bsqlite` package reads and writes each local catalog. Five C files
remain in the executable:

| File | What it handles |
| --- | --- |
| [channel.c](channel.c) | Child processes, monotonic time, peer connections, OpenSSL mutual TLS and the gateway relay |
| [native.c](native.c) | Worker supervision, signals, socket timeouts, shared counters, hard links, free space, file permissions, random IDs and file MD5 |
| [storage_crypto.c](storage_crypto.c) | Loading the storage key, deriving file keys, buffering encrypted blocks and authenticating headers and payloads with OpenSSL |
| [tls.c](tls.c) | OpenSSL sessions for S3 workers and certificate checks for the local health probe |
| [transport.c](transport.c) | libcurl request signing and streaming callbacks for external replication and repair |

## Verify

See the [standalone and three-voter benchmarks](benchmarks/README.md) for
memory, CPU, throughput and request latency. Run `make benchmark` on Linux
to measure a local build with disposable Docker volumes.

```sh
make test          # Blood tests, AWS CLI v2, boto3 and system tests; needs uv
make js-test       # AWS SDK v3; needs Node 24+ and npm
make console-test  # Playwright; needs Chromium on PATH or installed by Playwright
make image
make ha-test       # same image, disposable four-node kind cluster
make power-test    # cut power to a disposable Linux guest with four ext4 disks
python3 tests/docker_test.py
uv run --with boto3 python tests/load.py --objects 10000
uv run --with boto3 python tests/large_test.py  # requires 10 GiB free
composer install --working-dir=tests/php --no-plugins --no-scripts
uv run --with boto3 python tests/clients.py go php rclone terraform
# Set S3_TESTS to the Ceph s3-tests checkout pinned in .github/workflows/conformance.yml
uv run --with boto3 python tests/clients.py ceph  # 284 selected cases, tests/ceph.txt
```

The suite uses temporary storage, credentials and local ports. It exercises
concurrent writes, stale reads, a worker crash during overwrite, restart,
corruption detection, a 136 MiB multipart transfer, replica downtime and
client interoperability. The GitHub Actions workflow repeats these checks on Linux.

### Guest power loss

On Linux amd64, `make power-test` builds a separate Debian test image
with QEMU. It uses software emulation and needs no KVM device or
privileged container. The test runs with Docker networking disabled.
Each of the three voters and the standalone server gets its own 256 MiB
ext4 disk. The disk images survive guest resets and disappear when the
test container exits.

The driver stops the leader while it links files into checkpoint 128 and
kills QEMU before the checkpoint is published. On reboot it starts the
former leader alone and checks that it refuses GET, PUT and DELETE. Once
the voters have quorum, it compares the version IDs and bytes with the
client's records. It cuts guest power again after a successful overwrite
and repeats the checks. SQLite's integrity check, current keys, version
IDs, sizes, quota usage and pending writes must agree with the recovered
objects on each volume.
