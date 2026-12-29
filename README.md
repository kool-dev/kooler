# Kooler

Kooler is a Linux S3-compatible storage server written in Blood. It streams object
data to local disk and supports single-writer replication to multiple nodes.
It listens on `127.0.0.1:9000` and stores objects under `./data` by default.
This is a pre-production release. Review [operational limits](OPERATIONS.md)
before storing important data.

Follow the [development checklist](ROADMAP.md) for current work, test results
and the remaining production requirements.

## Kubernetes

The [Helm chart](deploy/kooler/README.md) supports a lightweight single pod,
one pod on replicated CSI storage, and an experimental three-voter HA mode.
Both modes use the same Blood executable and Docker image. `kooler cluster`
runs a fixed three-voter Raft group with a dedicated PVC per pod and mutual
TLS between peers. `kooler serve` runs standalone and skips replication
tracking until peers or a sender are configured. Chart 0.7.0 adds
[single-voter replacement](deploy/kooler/README.md#replace-one-lost-ha-volume)
with a maintenance window. **Chart 0.6.0 and later require fresh
HA volumes when migrating from the experimental 0.5.0 HA format.**

## Run

Install Blood 0.0.26, Clang 16+, OpenSSL 3, SQLite and libcurl development
headers (`libssl-dev libsqlite3-dev libcurl4-openssl-dev` on Ubuntu 24.04).
Native bindings handle process supervision, socket timeouts, shared counters,
file MD5, TLS, catalog transactions and signed replication transport.

```sh
blood pkg fetch
blood build --release -o kooler
export KOOLER_ACCESS_KEY=local
export KOOLER_SECRET_KEY="$(openssl rand -hex 32)"
./kooler serve
```

Keep the credentials for the client and future restarts. Use a dedicated, trusted
data directory with one server instance. The server requires both variables, and
that one identity has full access to every bucket.

Open [the console](http://127.0.0.1:9000/.kooler/) and enter those credentials.
It signs API requests with Web Crypto and keeps credentials in page memory.
Use `localhost`, `127.0.0.1`, or HTTPS. The console supports creating and
deleting buckets, listing and filtering keys, uploading, downloading and deleting
files. Downloads in the browser use a Blob; use an SDK for large transfers.

## Docker Compose

Export the same credentials as above. From this repository, run `make image`
then `docker compose up -d --wait` to use the local build. Compose
binds the host port to loopback, runs without root privileges and persists data
in the `objects` volume. `docker compose down` keeps the volume; `down -v` erases it.

To use the Linux amd64 image from GitHub Container Registry, set `KOOLER_IMAGE`:

```sh
export KOOLER_IMAGE=ghcr.io/kool-dev/kooler:0.9.0
docker compose pull
docker compose up -d --wait
curl -fsS http://127.0.0.1:9000/.kooler/ready
```

For an existing Compose project, add the service and named volume from
[`compose.yaml`](compose.yaml). Other containers on that network can use
`http://kooler:9000` with path-style S3 requests. Use `http://127.0.0.1:9000`
from the host. Generate presigned URLs with the hostname clients will use.

The `v0.9.0` Git tag builds and smoke-tests `ghcr.io/kool-dev/kooler:0.9.0`
in GitHub Actions. Pin the digest reported by the workflow for deployments.

## Configuration

Optional settings:

| Variable | Meaning |
| --- | --- |
| `KOOLER_DATA` | Storage directory, default `./data` |
| `KOOLER_PORT` | HTTP port, default `9000` |
| `KOOLER_BIND` | `127.0.0.1` or `0.0.0.0`. The Docker image uses `0.0.0.0` inside the container. |
| `KOOLER_UI` | Trusted console asset directory, default `./console`. Keep it separate from object storage. |
| `KOOLER_METRICS_TOKEN` | Optional bearer token for Prometheus; SigV4 authentication also works. |
| `KOOLER_DOMAIN` | Lowercase hostname without a port, e.g. `storage.test`, to accept `bucket.storage.test` in addition to path-style requests. Configure DNS separately. |
| `KOOLER_CORS_ORIGIN` | Single allowed browser origin, e.g. `http://localhost:5173`. Unset disables CORS. |
| `KOOLER_WORKERS` | Prefork processes, 1–128, default 8 |
| `KOOLER_TLS_CERT`, `KOOLER_TLS_KEY` | PEM chain and private key; set both to enable HTTPS |
| `KOOLER_SSE_KEY_FILE` | Path to 32 raw random bytes. Encrypts new payloads with AES-256-GCM. See [key handling and migration](OPERATIONS.md#payload-encryption). |
| `KOOLER_BUCKET_QUOTA` | Maximum current payload bytes per bucket; zero disables |
| `KOOLER_MIN_FREE_BYTES` | Stop streamed uploads below this free-space threshold; zero disables |
| `KOOLER_AUDIT` | Set to `1` for JSON events on stderr for S3 dispatch, authentication denials and rejected bodies |
| `KOOLER_PEERS`, `KOOLER_WRITE_QUORUM` | Replica destinations and minimum acknowledgements including the primary; see [operations](OPERATIONS.md) |

## Operations

```sh
./kooler health    # probe the running local server and its staging directory
./kooler stats     # count committed buckets, objects and payload bytes
./kooler verify    # read and verify each committed object; nonzero exit on error
./kooler repair    # offline recovery of current objects from trusted peers
./kooler user-add app example write 3600  # prints credentials; keep output private
./kooler user-list
./kooler user-remove app
./kooler backup /mnt/backups/kooler-001
./kooler split /mnt/backups/kooler-001 /disk-a/001 /disk-b/001 /disk-c/001
./kooler recover /disk-a/001 /disk-c/001 /mnt/backups/recovered
KOOLER_DATA=/mnt/new-store ./kooler restore /mnt/backups/kooler-001
./kooler maintain --once
```

`stats`, `verify`, backup and maintenance hold exclusive locks during their scans.
See [OPERATIONS.md](OPERATIONS.md) for replication, monitoring and recovery.

## Use an existing S3 client

Configure the client with the same credentials, endpoint `http://127.0.0.1:9000`,
region `us-east-1`, Signature Version 4 and path-style addressing. In a shell
with the server credentials available:

```sh
export AWS_ACCESS_KEY_ID="$KOOLER_ACCESS_KEY"
export AWS_SECRET_ACCESS_KEY="$KOOLER_SECRET_KEY"
export AWS_DEFAULT_REGION=us-east-1
export AWS_ENDPOINT_URL_S3=http://127.0.0.1:9000
aws s3 mb s3://example
aws s3 cp README.md s3://example/docs/readme.md
aws s3 ls s3://example/ --recursive
aws s3 presign s3://example/docs/readme.md --expires-in 300
```

For a presigned upload, generate the URL on a trusted backend using boto3:

```python
import boto3
from botocore.config import Config

s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:9000",
                  region_name="us-east-1", config=Config(
                      signature_version="s3v4", s3={"addressing_style": "path"}))
url = s3.generate_presigned_url("put_object", ExpiresIn=300,
    Params={"Bucket": "example", "Key": "uploads/photo.jpg", "ContentType": "image/jpeg"})
```

Send a `PUT` to that URL with `Content-Type: image/jpeg` and the raw bytes.
The HTTP method, host, path, query and signed headers must match. Treat the
URL as a bearer credential. URLs can be valid for up to seven days.

## Compatibility and limits

- Buckets: create, list, head, location, delete when empty. Recreating an
  existing owned bucket is idempotent. Deleting a bucket discards pending
  multipart uploads. ACL reads report private ownership; public grants are rejected.
- Objects: put, get, head, copy, delete, bulk delete, single byte ranges,
  ETags, conditional reads by date, `If-Match` and `If-None-Match` on ordinary object requests, user
  metadata, common content headers and signed download response overrides.
- Listings: ListObjects and ListObjectsV2 with prefix, delimiter, URL encoding,
  markers and continuation tokens. SQLite indexes current keys. Version and
  multipart upload listings scan the filesystem and support prefix, delimiter,
  URL encoding and paired pagination markers.
- Bucket and object tags, versioning, delete markers, bucket default retention,
  legal holds and per-version GOVERNANCE and COMPLIANCE retention. Standalone
  lifecycle maintenance supports prefix, tag and size filters, date and age
  expiration, noncurrent versions, orphan markers and incomplete uploads.
  HA stores lifecycle rules but does not execute them.
  These features have partial S3 coverage and no compliance certification.
- SigV4 browser POST using primary or scoped credentials, exact and prefix conditions
  and content length ranges. The file must come last. The whole form must fit
  in 4 MiB; use presigned PUT or multipart for larger files.
- Multipart: initiate, upload or replace parts, copy part ranges, paginate uploads and parts, complete
  and abort. Uploads survive restarts. New upload IDs include initiation time
  so clients can abort uploads as they page through a key. For older random
  IDs, fetch the next page before aborting the upload used as its marker.
  Retrying completion with the same
  upload ID and body returns the original result while that generation is current.
  On `main`, new multipart objects support GET and HEAD by `partNumber`.
  `GetObjectAttributes` returns selected ETag, size, storage class, checksum
  and paginated part details, including on retained versions. Review the
  [storage upgrade notes](OPERATIONS.md#multipart-storage-upgrade) before deployment.
- Limits: fixed-length PUT and completed multipart objects up to **5 TiB**,
  10,000 parts, 5 GiB per fixed-length part, 5 MiB minimum except the last.
  HTTP `Transfer-Encoding: chunked` remains limited to 4 GiB minus one byte.
  These are protocol limits, not tested capacity claims. Control bodies are
  buffered up to 4 MiB. Supports HTTP chunked transfer, AWS `aws-chunked`
  encoding, signed streaming payloads and trailing checksums.
- Integrity: verifies Content-MD5, SHA-256, SHA-1, CRC32, CRC32C and CRC64NVME request
  checksums. `x-kooler-sha256` reports the full stored payload digest on new
  objects. On `main`, multipart completion supports FULL_OBJECT (CRC32,
  CRC32C, CRC64NVME) and COMPOSITE (CRC32, CRC32C, SHA1, SHA256).
  Full GET and HEAD return the stored checksum with `ChecksumMode=ENABLED`.
  Range reads omit the whole-object checksum. Objects completed before this
  feature retain their original metadata.
- Server-side encryption with a locally managed key and `AES256` responses.
  Bucket policies for authenticated principals support explicit denies, exact or
  trailing-wildcard resources, and secure transport conditions.
  No KMS, SSE-C, general IAM, anonymous access or live erasure coding.
  Automatic failover is limited to the experimental HA chart. Offline snapshots support 2+1
  erasure coding. Error semantics, multipart listing filters and optional headers
  have partial S3 coverage. Blood's cryptography is pre-alpha and unaudited.

## Verify

```sh
make test          # Blood tests, AWS CLI v2, boto3 and system tests; needs uv
make js-test       # AWS SDK v3; needs Node 24+ and npm
make console-test  # Playwright; needs Chromium on PATH or installed by Playwright
make image
make ha-test       # same image, disposable four-node kind cluster
python3 tests/docker_test.py
uv run --with boto3 python tests/load.py --objects 10000
uv run --with boto3 python tests/large_test.py  # requires 10 GiB free
composer install --working-dir=tests/php --no-plugins --no-scripts
uv run --with boto3 python tests/clients.py go php rclone terraform
# Set S3_TESTS to the Ceph s3-tests checkout pinned in .github/workflows/conformance.yml
uv run --with boto3 python tests/clients.py ceph  # 226 selected cases, tests/ceph.txt
```

The suite uses temporary storage, credentials and local ports. It exercises
concurrent writes, stale reads, a worker crash during overwrite, restart,
corruption detection, a 136 MiB multipart transfer, replica downtime and
client interoperability. The GitHub Actions workflow repeats these checks on Linux.
