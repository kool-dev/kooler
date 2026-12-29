<p align="center">
  <a href="https://kool.dev"><img src="launch/kool.png" alt="Kool.dev" width="200"></a>
</p>

# Kooler

Kooler is an S3-compatible object storage server written in Blood. It streams
uploads to disk and includes a browser console. Run it on a single Linux host
or use the same image on Kubernetes.

[Docker](#docker) · [Docker Compose](#docker-compose) · [Helm](#kubernetes-with-helm) · [S3 clients](#use-an-existing-s3-client) · [Compatibility](COMPATIBILITY.md) · [Roadmap](ROADMAP.md)

**Pre-production.** Keep an independent backup of important data. The
three-node HA mode is experimental. See [operations and recovery](OPERATIONS.md).

## Docker

The public image runs on Linux amd64. You can pull it without a GitHub
account or a checkout of this repository.

```sh
export KOOLER_IMAGE=ghcr.io/kool-dev/kooler:0.9.0
export KOOLER_ACCESS_KEY=local
export KOOLER_SECRET_KEY="$(openssl rand -hex 32)"

docker run -d --name kooler \
  -p 127.0.0.1:9000:9000 \
  -e KOOLER_ACCESS_KEY -e KOOLER_SECRET_KEY \
  -v kooler-data:/data \
  "$KOOLER_IMAGE"

curl --retry 6 --retry-all-errors --retry-delay 1 -fs http://127.0.0.1:9000/.kooler/ready
```

The readiness check prints `ready` once the server starts. If it stays
silent, check `docker logs kooler`. Save the generated secret in a password
manager. This account has full access
to every bucket. Reuse the same credentials when you recreate the container.
`docker stop kooler` stops the server. `docker start kooler` starts it again
with the same `kooler-data` volume.

### Upload your first file

Open the [console](http://127.0.0.1:9000/.kooler/) and sign in with
`KOOLER_ACCESS_KEY` and `KOOLER_SECRET_KEY`. Create a bucket, open it and
choose **Upload file**. You can filter, download and delete objects there.

![Kooler console showing files in the launch-assets bucket](launch/objects.png)

The console keeps credentials in page memory and signs requests with Web
Crypto. Use `localhost`, `127.0.0.1` or HTTPS. Browser downloads buffer the
file in memory, so use the [AWS CLI or an SDK](#use-an-existing-s3-client)
for large transfers.

## Docker Compose

Run one example at a time. Both bind port 9000 and use separate volumes.
Export the credentials from the Docker example first.
From the repository root, run:

```sh
export KOOLER_IMAGE=ghcr.io/kool-dev/kooler:0.9.0
docker compose pull
docker compose up -d --wait
curl -fsS http://127.0.0.1:9000/.kooler/ready
```

To add Kooler to an existing project, paste this service and volume into
your Compose file. The repository's [compose.yaml](compose.yaml) also lets
you override the image and set a metrics token.

```yaml
services:
  kooler:
    image: ghcr.io/kool-dev/kooler:0.9.0
    environment:
      KOOLER_ACCESS_KEY: ${KOOLER_ACCESS_KEY:?set KOOLER_ACCESS_KEY}
      KOOLER_SECRET_KEY: ${KOOLER_SECRET_KEY:?set KOOLER_SECRET_KEY}
    ports:
      - "127.0.0.1:9000:9000"
    volumes:
      - objects:/data
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    restart: unless-stopped
    stop_grace_period: 35s
volumes:
  objects:
```

`docker compose down` keeps the `objects` volume. **`docker compose down -v`
deletes the volume and its data.**

## Use an existing S3 client

| Setting | Value |
| --- | --- |
| Endpoint on the host | `http://127.0.0.1:9000` |
| Endpoint on the Compose network | `http://kooler:9000` |
| Region | `us-east-1` |
| Signing and addressing | Signature V4, path-style |
| Credentials | `KOOLER_ACCESS_KEY` and `KOOLER_SECRET_KEY` |

With AWS CLI v2, run this in the shell where you exported the credentials.
The final command prints `hello from Kooler`.

```sh
export AWS_ACCESS_KEY_ID="$KOOLER_ACCESS_KEY"
export AWS_SECRET_ACCESS_KEY="$KOOLER_SECRET_KEY"
export AWS_DEFAULT_REGION=us-east-1
export AWS_ENDPOINT_URL_S3=http://127.0.0.1:9000
aws s3 mb s3://example
printf 'hello from Kooler\n' | aws s3 cp - s3://example/hello.txt
aws s3 cp s3://example/hello.txt -
```

Generate presigned URLs with the hostname the recipient will use. For
example, a browser on your laptop usually can't resolve `kooler:9000`.
See [presigned uploads and downloads](#presigned-uploads-and-downloads).

## Kubernetes with Helm

Use the [chart in this repository](deploy/kooler/README.md) with Linux
amd64 nodes. Choose a profile before creating the storage claims:

| Mode | Storage | What happens if a pod fails |
| --- | --- | --- |
| [Standalone](deploy/kooler/values-small.yaml) (`kooler serve`, `mode: single`) | One PVC, 10 GiB in the small profile | Kubernetes restarts the server on the same storage. |
| [Cluster](deploy/kooler/values-ha.yaml) (`kooler cluster`, `mode: ha`) | Three independent 100 GiB PVCs | Two surviving nodes can elect a leader and continue serving requests. |

Cluster mode uses Raft automatically. Each node stores a full copy. Point
clients at the same S3 Service regardless of which node leads. For one
server on replicated storage, see the [standalone CSI option](deploy/kooler/README.md#install).

For a new single-pod installation, use a cluster with a default StorageClass.
Use the [public Helm repository](https://kool-dev.github.io/kooler/) with the credentials exported above. For a
shared cluster, provision `kooler-credentials` with your secret manager.

```sh
helm repo add kooler https://kool-dev.github.io/kooler/
helm repo update kooler
kubectl create namespace storage
printf 'KOOLER_ACCESS_KEY=%s\nKOOLER_SECRET_KEY=%s\n' \
  "${KOOLER_ACCESS_KEY:?}" "${KOOLER_SECRET_KEY:?}" |
  kubectl -n storage create secret generic kooler-credentials --from-env-file=/dev/stdin
helm upgrade --install storage kooler/kooler -n storage \
  --version 0.9.0 --set storage=10Gi,workers=2 \
  --wait --timeout 10m
kubectl -n storage port-forward svc/storage 9000:9000
```

Pods can reach `http://storage.storage.svc:9000`. While port forwarding
runs, you can use the local console and AWS CLI examples above.

For [three-voter HA](deploy/kooler/README.md#three-voter-ha-experimental),
start with fresh volumes and a dedicated peer TLS Secret. Follow the two-step
bootstrap procedure before sending traffic. Never switch an existing release
between single and HA mode. See [online backups](deploy/kooler/README.md#online-ha-backups)
and [voter replacement](deploy/kooler/README.md#replace-one-lost-ha-volume).
Migrating from the 0.5.0 HA format requires fresh claims.

## Configuration

On `main`, set `KOOLER_OWNER_ID` to a unique account ID for each deployment
if clients send `ExpectedBucketOwner` or `ExpectedSourceBucketOwner`. Use
the same value on all voters. By default, Kooler checks against the canonical
owner ID returned by `ListBuckets`, which is shared across installations.
The `0.9.0` image does not enforce these checks.

Pass these settings as environment variables. The image sets `KOOLER_DATA=/data`
and `KOOLER_UI=/console`. The defaults below apply to the standalone binary.

| Variable | Meaning |
| --- | --- |
| `KOOLER_DATA` | Storage directory, default `./data` |
| `KOOLER_PORT` | HTTP port, default `9000` |
| `KOOLER_BIND` | `127.0.0.1` or `0.0.0.0`. The Docker image uses `0.0.0.0` inside the container. |
| `KOOLER_UI` | Trusted console asset directory, default `./console`. Keep it separate from object storage. |
| `KOOLER_METRICS_TOKEN` | Optional bearer token for Prometheus; SigV4 authentication also works. |
| `KOOLER_DOMAIN` | Lowercase hostname without a port, e.g. `storage.test`, to accept `bucket.storage.test` in addition to path-style requests. Configure DNS separately. |
| `KOOLER_CORS_ORIGIN` | Optional default browser origin, e.g. `http://localhost:5173`. On `main`, [bucket rules](#bucket-cors) take precedence. |
| `KOOLER_WORKERS` | Prefork processes, 1–128, default 8 |
| `KOOLER_TLS_CERT`, `KOOLER_TLS_KEY` | PEM chain and private key; set both to enable HTTPS |
| `KOOLER_SSE_KEY_FILE` | Path to 32 raw random bytes. Encrypts new payloads with AES-256-GCM. See [key handling and migration](OPERATIONS.md#payload-encryption). |
| `KOOLER_BUCKET_QUOTA` | Maximum current payload bytes per bucket; zero disables |
| `KOOLER_MIN_FREE_BYTES` | Stop streamed uploads below this free-space threshold; zero disables |
| `KOOLER_AUDIT` | Set to `1` for JSON events on stderr for S3 dispatch, authentication denials and rejected bodies |
| `KOOLER_PEERS`, `KOOLER_WRITE_QUORUM` | Optional [standalone S3 mirrors](OPERATIONS.md#standalone-s3-mirrors). Leave unset in cluster mode. |

## Bucket CORS

On `main`, allow a web app to read objects using presigned URLs:

```sh
aws --endpoint-url http://localhost:9000 s3api put-bucket-cors \
  --bucket photos --cors-configuration \
  '{"CORSRules":[{"AllowedOrigins":["https://app.example.org"],"AllowedMethods":["GET","HEAD"],"ExposeHeaders":["ETag"]}]}'
```

Use `get-bucket-cors` to inspect the rules. `delete-bucket-cors` restores
`KOOLER_CORS_ORIGIN` if configured. Leave that variable unset to disable
cross-origin access by default. The first rule matching the origin, method
and every requested header applies. Clients still need S3 authorization.

## Operations

For a running Docker container, use `docker exec kooler /kooler health`.
With Compose, use `docker compose exec kooler /kooler health`. The standalone
examples below assume you have a local binary. Run offline recovery commands
with the server stopped. For HA, use the [cluster procedures](deploy/kooler/README.md#online-ha-backups).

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

## Presigned uploads and downloads

From a checkout, use the `example` bucket you created above to upload this
README and generate a five-minute download link:

```sh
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

Check the [S3 operation matrix](COMPATIBILITY.md) for your client's API calls.
It covers `main`. The `0.9.0` image predates the multipart index, expanded
checksum responses and conditional delete fixes. **Do not rely on conditional
deletes in `0.9.0`.**

<details>
<summary>Storage limits, checksums, authentication and feature details</summary>

- Buckets: create, list, head, location, delete when empty. Recreating an
  existing owned bucket is idempotent. Deleting a bucket discards pending
  multipart uploads. ACL reads report private ownership; public grants are rejected.
  On `main`, new buckets use [BucketOwnerEnforced](OPERATIONS.md#bucket-ownership)
  and enable all four [Public Access Block settings](OPERATIONS.md#bucket-public-access-block).
  Omit upload ACLs or use `bucket-owner-full-control`.
- Objects: put, get, head, copy, delete, bulk delete, single byte ranges,
  ETags, conditional reads by date, `If-Match` and `If-None-Match` on ordinary object requests, user
  metadata, common content headers and signed download response overrides.
- On `main`, `ListBuckets` accepts `Prefix`, `MaxBuckets`, `ContinuationToken`
  and `BucketRegion` (`us-east-1`). With any of these parameters, the default
  page size is 10,000. Without them the response includes all buckets. Keep
  the same prefix when resuming. Rotating `KOOLER_SECRET_KEY` invalidates
  outstanding bucket tokens. Each page scans the bucket directory.
- Listings: ListObjects and ListObjectsV2 with prefix, delimiter, URL encoding,
  markers and continuation tokens. SQLite indexes current keys. Version and
  multipart upload listings scan the filesystem and support prefix, delimiter,
  URL encoding and paired pagination markers.
- Bucket and object tags, versioning, delete markers, bucket default retention,
  legal holds and per-version GOVERNANCE and COMPLIANCE retention. Standalone
  lifecycle maintenance supports prefix, tag and size filters, date and age
  expiration, noncurrent versions, orphan markers and incomplete uploads.
  On `main`, [HA cleanup](deploy/kooler/README.md#ha-lifecycle-cleanup) is
  opt-in with `haExpirySeconds`. The `0.9.0` HA image only stores rules.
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
  On `main`, [bucket encryption rules](OPERATIONS.md#bucket-encryption-defaults)
  can block SSE-C uploads. Deleting a rule keeps the storage key active.
  Bucket policies for authenticated principals support explicit denies, exact or
  trailing-wildcard resources, and secure transport conditions.
  No KMS, SSE-C, general IAM, anonymous access or live erasure coding.
  Automatic failover is limited to the experimental HA chart. Offline snapshots support 2+1
  erasure coding. Error semantics, multipart listing filters and optional headers
  have partial S3 coverage. Blood's cryptography is pre-alpha and unaudited.

</details>

## Build from source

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

The binary listens on `127.0.0.1:9000` and writes to `./data` by default.
Give each standalone server its own data directory. To try a local image,
run `make image` and `KOOLER_IMAGE=kooler:local docker compose up -d --wait`.
Review the [storage upgrade notes](OPERATIONS.md#multipart-storage-upgrade)
before using an existing volume. For deployments, pin the registry digest
from the [release checklist](ROADMAP.md#1-release-verification).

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
python3 tests/docker_test.py
uv run --with boto3 python tests/load.py --objects 10000
uv run --with boto3 python tests/large_test.py  # requires 10 GiB free
composer install --working-dir=tests/php --no-plugins --no-scripts
uv run --with boto3 python tests/clients.py go php rclone terraform
# Set S3_TESTS to the Ceph s3-tests checkout pinned in .github/workflows/conformance.yml
uv run --with boto3 python tests/clients.py ceph  # 283 selected cases, tests/ceph.txt
```

The suite uses temporary storage, credentials and local ports. It exercises
concurrent writes, stale reads, a worker crash during overwrite, restart,
corruption detection, a 136 MiB multipart transfer, replica downtime and
client interoperability. The GitHub Actions workflow repeats these checks on Linux.
